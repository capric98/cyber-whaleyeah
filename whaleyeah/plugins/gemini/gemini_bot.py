import logging
import base64
from copy import deepcopy

from telegram import Update, Message
from telegram.ext import ContextTypes, CommandHandler

from google import genai
from google.genai import types

from humanfriendly import parse_size

from whaleyeah.plugins.openai_compatible import xgg_pb_link, remove_credentials
from whaleyeah.plugins.media_extractor import extract_media, AttachmentTooLargeError, AttachmentDownloadError
from whaleyeah.rich_message import (
    GIVE_UP_ERRORS,
    RICH_MESSAGE_MAX_LENGTH,
    ReplyUndeliverable,
    RichDraftStream,
    check_flood_control,
    reply_blocked_by_flood_control,
    reply_rich_message,
    reply_text_in_turn,
    retry_on_flood,
)
from .interactions import InteractionStream


logger = logging.getLogger(__name__)



class GeminiBot:
    def __init__(self, config: dict) -> None:
        self.client  = genai.Client(
            api_key=config.get("api_key"),
            http_options=types.HttpOptions(api_version="v1beta"),
        )
        self.model   = config.get("model", "gemini-3.5-flash-lite")
        self.command = config.get("command", "gemini")
        self.generation_config = config.get("generation_config", {})

        self.memory    = {}
        self.mem_queue: list[None|str] = [None] * int(config.get("memory_size", 10))

        self.whitelist_chat_ids: list[int] = config.get("whitelist_chat", [])
        self.whitelist_cache: dict[int, bool] = {}

        self.max_attach_size = parse_size(config.get("max_attachment_size", "10MiB"))


        self.tools = []
        for tool_name in config.get("tools", []):
            tool_name = tool_name.strip().lower().removeprefix("tool_")
            if tool_name in {"google_search", "url_context", "code_execution", "google_maps"}:
                self.tools.append({"type": tool_name})
                logger.info(f"Enabling Gemini tool: {tool_name}")
            else:
                logger.warning(f"Unsupported Gemini tool: {tool_name}")


    def remember(self, id: str, contents: list) -> None:
        if not self.mem_queue:
            return
        if id not in self.memory:
            if victim_id:=self.mem_queue.pop(0):
                self.memory.pop(victim_id, None)
            self.mem_queue.append(id)

        self.memory[id] = deepcopy(contents)


    async def _build_gemini_content(
        self,
        message: Message,
        reply_target_for_errors: Message,
        is_command: bool = False,
        command: str = "",
    ) -> dict | None:
        try:
            extracted = await extract_media(
                message=message,
                max_attach_size=self.max_attach_size,
                allowed_types={"photo", "audio", "document"},
                is_command=is_command,
                command=command,
            )
        except AttachmentTooLargeError as e:
            await reply_text_in_turn(reply_target_for_errors, str(e))
            return None
        except AttachmentDownloadError as e:
            error_str = f"failed to download attachment: {e}"
            logger.warning(error_str)
            await reply_text_in_turn(reply_target_for_errors, remove_credentials(error_str, message.get_bot().token.split(":")))
            return None

        parts = []
        if extracted.text:
            parts.append({"type": "text", "text": extracted.text})

        for att in extracted.attachments:
            media_type = att.mime_type.split("/", maxsplit=1)[0]
            parts.append({
                "type": media_type if media_type in {"image", "audio", "video"} else "document",
                "mime_type": att.mime_type,
                "data": base64.b64encode(att.bytes).decode("ascii"),
            })

        if not parts:
            return None

        return {"type": "user_input", "content": parts}


    def get_callback(self) -> CommandHandler:


        gemini = self
        async def gemini_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:

            msg  = update.effective_message
            if not msg: return

            if update.edited_message:
                await reply_text_in_turn(msg, "暂不支持更新对话内容！请重新发送更新后的对话内容。")
                return

            if msg.caption:
                command = msg.caption.split(" ", maxsplit=1)[0]
            else:
                command = msg.text.split(" ", maxsplit=1)[0] # type: ignore


            command = command.removeprefix("/")
            command = command.split("@", maxsplit=1)[0]


            sender = update.effective_user
            if not sender: return
            if sender.id in gemini.whitelist_cache:
                if not gemini.whitelist_cache[sender.id]:
                    return
            else:
                flag = False
                try:
                    for gid in gemini.whitelist_chat_ids:
                        if not flag:
                            xx = await update.get_bot().get_chat_administrators(chat_id=gid)
                            if xx:
                                xx = [it.user.id for it in xx]
                                if sender.id in xx:
                                    flag = True
                                    break
                except Exception as e:
                    logger.warning(f"failed to get admin list: {e}")

                gemini.whitelist_cache[sender.id] = flag
                if not flag: return


            reply_target   = msg.reply_to_message if msg.reply_to_message else msg

            if msg.caption:
                effective_text = msg.caption.removeprefix(f"/{command}").removeprefix(msg.get_bot().name).strip()
            elif msg.text:
                effective_text = msg.text.removeprefix(f"/{command}").removeprefix(msg.get_bot().name).strip()
            else:
                effective_text = ""

            if not effective_text:
                await reply_text_in_turn(reply_target, f"食用方式：/{command}@{update.get_bot().name.removeprefix('@')} 你好")
                return

            # Its reply would be given up; skip downloads and generation.
            if reply_blocked_by_flood_control(reply_target.chat_id):
                return

            contents       = []
            memory_id      = ""

            if msg.reply_to_message:
                memory_id    = f"msg {reply_target.id} in chat {reply_target.chat_id}"

                if memory_id in gemini.memory:
                    contents.extend(deepcopy(gemini.memory[memory_id]))
                else:
                    replied_content = await gemini._build_gemini_content(reply_target, reply_target)
                    if replied_content:
                        contents.append(replied_content)

            current_content = await gemini._build_gemini_content(msg, reply_target, is_command=True, command=command)
            if not current_content:
                # The error, if any, was reported; never answer the history without the new prompt.
                return
            contents.append(current_content)


            if contents:
                logger.debug(contents)

                bot = update.get_bot()

                msg = None
                resp_text: str = ""
                resp_image: bytes | None = None
                response = InteractionStream()
                model_steps = None

                drafts = RichDraftStream(
                    bot,
                    chat_id=reply_target.chat_id,
                    draft_id=update.update_id,
                    message_thread_id=getattr(reply_target, "message_thread_id", None),
                    send_typing=lambda: reply_target.reply_chat_action("typing"),
                )

                async def generate() -> None:
                    nonlocal resp_text, resp_image, model_steps
                    stream = await gemini.client.aio.interactions.create(
                        model=gemini.model,
                        input=contents,
                        tools=gemini.tools,
                        generation_config=gemini.generation_config,
                        stream=True,
                        store=False,
                    )

                    async with stream:
                        async for event in stream:
                            response.consume(event)
                            resp_text = response.text
                            drafts.update(resp_text)
                    steps = response.finish()
                    resp_image = response.image_bytes
                    model_steps = steps

                async with drafts:
                    try:
                        # Cancelled, to stop paying for it, once the answer cannot be delivered.
                        await drafts.guard(generate())
                    except ReplyUndeliverable:
                        return
                    except Exception as e:
                        error_str = remove_credentials(f"{e}", bot.token.split(":"))
                        resp_text += f"\n\n❌ 生成内容时出错:\n{error_str}"

                # A typing or draft call still in flight may have found it out only now.
                if drafts.undeliverable:
                    return

                try:
                    # Model may response an image only.
                    if resp_text:
                        if len(resp_text) > RICH_MESSAGE_MAX_LENGTH:
                            check_flood_control(reply_target.chat_id)
                            pb_url = await xgg_pb_link(text=resp_text, title=effective_text)
                            logger.info(f"too long rich response, upload to pastebin: {pb_url}")
                            msg = await retry_on_flood(lambda: reply_target.reply_text(pb_url), chat_id=reply_target.chat_id)
                        else:
                            # Plain text keeps the rich reply's turn, so replies stay in order.
                            msg = await retry_on_flood(
                                lambda: reply_rich_message(reply_target, markdown=resp_text),
                                fallback=lambda: reply_target.reply_text(resp_text),
                                chat_id=reply_target.chat_id,
                            )

                    # Remember the conversation as soon as the text reply is visible, so
                    # replies to it keep their history while the image is still being sent.
                    if msg and model_steps is not None:
                        gemini.remember(f"msg {msg.id} in chat {msg.chat_id}", contents=[*contents, *model_steps])

                    # If there's an image, send it as well.
                    if resp_image:
                        imsg = await retry_on_flood(
                            lambda: reply_target.reply_photo(photo=resp_image), chat_id=reply_target.chat_id,
                        )
                        if not msg and model_steps is not None:
                            gemini.remember(f"msg {imsg.id} in chat {imsg.chat_id}", contents=[*contents, *model_steps])

                except GIVE_UP_ERRORS as e:
                    # Flood control, or the chat cannot be reached: an error report would not help.
                    logger.error(f"gave up replying: {e}")
                except Exception as e:
                    logger.error(e)
                    error_str = remove_credentials(f"{e}", update.get_bot().token.split(":"))
                    await reply_text_in_turn(reply_target, error_str)



            logger.debug(update)


        return CommandHandler(
            command=self.command,
            callback=gemini_callback,
        )


def get_handler(config: dict) -> CommandHandler:
    gemini = GeminiBot(config)
    return gemini.get_callback()
