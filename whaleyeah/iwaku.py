import asyncio
import html
import json
import logging
import math
import re
import time

import jieba

from telegram import Message, Update, InlineQueryResultArticle, InputTextMessageContent, ReplyParameters
from telegram.ext import MessageHandler, InlineQueryHandler, ContextTypes, filters
from telegram.constants import ParseMode

from telegramify_markdown import markdownify

from .database import mob
from .megaphone import _megaphone_callback


__LOCATE_COMMAND__ = "/portal"
_LOCATE_PATTERN = re.compile(rf"{__LOCATE_COMMAND__} (-?[0-9]+) ([0-9]+)")


SEARCH_PAGE_SIZE = 10


logger = logging.getLogger(__name__)
plugins_from_server = {}
IWAKU_PRIVILEGE_CACHE_TTL = 300
_iwaku_uid_whitelist: dict[int, tuple[bool, float]] = {}


async def _has_iwaku_privilege(bot, user_id: int) -> bool:
    now = time.monotonic()
    cached = _iwaku_uid_whitelist.get(user_id)
    if cached is not None and now - cached[1] < IWAKU_PRIVILEGE_CACHE_TTL:
        return cached[0]

    try:
        administrators = await bot.get_chat_administrators(chat_id=mob.GROUP_ID)
    except Exception as exc:
        # Do not turn transient Telegram API failures into persistent denials.
        _iwaku_uid_whitelist.pop(user_id, None)
        logger.warning(
            "failed to check privilege for user %s in chat %s: %s",
            user_id,
            mob.GROUP_ID,
            exc,
        )
        return False

    allowed = any(member.user.id == user_id for member in administrators)
    _iwaku_uid_whitelist[user_id] = (allowed, now)
    return allowed


async def _may_locate(bot, msg: Message) -> bool:
    # An anonymous administrator writes as the group itself, with a placeholder bot as from_user.
    if msg.sender_chat and msg.sender_chat.id == mob.GROUP_ID: return True
    return msg.from_user is not None and await _has_iwaku_privilege(bot, msg.from_user.id)

def iwaku_history_handler() -> MessageHandler:
    jieba.setLogLevel(logger.getEffectiveLevel())
    return MessageHandler(filters=None, callback=_iwaku_history_callback)
def iwaku_inline_handler() -> InlineQueryHandler:
    return InlineQueryHandler(callback=_iwaku_inline_callback)
def iwaku_locate_handler() -> MessageHandler:
    return MessageHandler(filters=filters.COMMAND, callback=_iwaku_locate_callback)
def iwaku_plugins_copy(p: dict) -> None:
    global plugins_from_server
    plugins_from_server = p


def _exported_group_id(group_id: int) -> int:
    """Return the id Telegram Desktop exports for a group, under which recover.py stores its messages."""
    supergroup_offset = 10**12
    return -group_id - supergroup_offset if group_id < -supergroup_offset else -group_id


def trim_tokens(tokens: list[str]) -> list[str]:
    results = []
    tmemory = set()

    for v in tokens:
        v = v.strip()
        if len(v.encode())<=1 and (not v.isalpha()): continue
        if v not in tmemory:
            tmemory.add(v)
            results.append(v)

    return results


async def _iwaku_history_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context: pass

    prefix = []
    text   = ""

    if update.effective_user.is_bot: return

    msg = update.effective_message
    if msg.via_bot: return
    if msg.forward_origin: return

    if msg:
        if msg.text:
            text = msg.text
            if text.startswith("/"):
                if await _megaphone_callback(update, context):
                    return
        else:
            text = msg.caption
            if msg.audio: prefix = ["[音乐]", " "]
            if msg.document: prefix = ["[文件]", " "]
            if msg.animation: prefix = ["[动画]", " "]
            if msg.game: ["[游戏]", " "]
            if msg.photo: prefix = ["[图片]", " "]
            if msg.video: prefix = ["[视频]", " "]
            if msg.voice: prefix = ["[语音]", " "]

    if not text: return
    for k, v in plugins_from_server.items():
        if text.startswith(f"/{k}") and v:
            await v.callback(update, context)
            return


    seg = prefix + await asyncio.to_thread(jieba.lcut_for_search, text)

    text = "".join(prefix) + text

    jmsg = update.to_json()
    logger.debug(text)
    # logger.info(sys.getsizeof(jmsg)) ~1KB


    try:
        mob_doc = {
            "from": msg.from_user.id,
            "chat": msg.chat_id,
            "mid": msg.id,
            "text": text,
            "date": msg.date,
            "json": jmsg, # original json
            "tokens": trim_tokens(seg),
        }

        # Unfortunately, a bot cannot get deleted messages.
        if msg==update.edited_message:
            await mob.history.find_one_and_replace(
                {"$and": [
                    {
                        "from": msg.from_user.id,
                        "chat": msg.chat_id,
                        "mid": msg.id,
                    }
                ]},
                mob_doc,
            )
        else:
            await mob.history.insert_one(mob_doc)

    except Exception as e:
        logger.warning(f"failed to write history: {e}")


async def _iwaku_inline_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # {"$and": [{"chat": msg.chat_id, "from": msg.from_user.id}, {"tokens": a}, {"tokens": b}, ...]}
    if not context: pass
    query_start_time = time.time()

    query = update.inline_query.query
    if not query: return

    query = query.split(" ")
    try:
        page  = int(query[-1])
        query = " ".join(query[:-1])
    except ValueError:
        page = 1
        query = " ".join(query)

    query        = query.strip()
    query_tokens = await asyncio.to_thread(jieba.lcut_for_search, query)
    query_tokens = trim_tokens(query_tokens)

    if query_tokens:
        if not await _has_iwaku_privilege(
            context.bot,
            update.inline_query.from_user.id,
        ):
            return


        # Only administrators of the configured group get here, so search only that group.
        # Its exported id can also be the id of a user, and thus of a private chat. Only
        # recover.py stores the chat type "message", which Telegram never uses. Message text
        # cannot imitate it, because its quotes are escaped in the JSON.
        filter = {
            "$or": [
                {"chat": mob.GROUP_ID},
                {"chat": _exported_group_id(mob.GROUP_ID), "json": {"$regex": '"type": "message"'}},
            ],
        }
        filter |= {"$text": {"$search": " ".join(query_tokens)}} if mob.use_text_search else {"tokens": {"$all": query_tokens}}

        cursor = mob.history.find(filter)
        cursor = cursor.sort("date", -1)

        count = await mob.history.count_documents(filter)
        # docs  = await cursor.to_list(length=page*SEARCH_PAGE_SIZE)
        # docs  = await cursor.to_list(length=None)
        # count = len(cursor)

        query_elapsed = time.time() - query_start_time
        logger.info(f"query for \"{query}\" in {1000*query_elapsed:.2f} ms")


        results = [
            InlineQueryResultArticle(
                id='info',
                title='Page {} of {} (Find {} records in {:.0f}ms).'.format(page, math.ceil(count / SEARCH_PAGE_SIZE), count, query_elapsed*1000),
                # title='Total:{}. Page {} of ?'.format(count, page),
                input_message_content=InputTextMessageContent('/help')
            )
        ]

        if page!=1: cursor = cursor.skip(SEARCH_PAGE_SIZE*(page-1))
        for _ in range(SEARCH_PAGE_SIZE*(page-1), min(SEARCH_PAGE_SIZE*page+1, count)):
            doc = await cursor.next()

            doc_update = update.de_json(json.loads(doc["json"]), update.get_bot())
            message    = doc_update.effective_message
            eff_text   = message.text if message.text else message.caption
            # logger.debug(doc_update)
            results.append(
                InlineQueryResultArticle(
                    id=message['id'],
                    title='{}'.format(eff_text[:100]),
                    description=message['date'].strftime("%Y-%m-%d").ljust(40) + message.from_user.full_name,
                    # input_message_content=InputTextMessageContent(
                    #     '{}<a href="{}">「From {}」</a>'.format(html.escape(eff_text), message['link'], message.from_user.name),parse_mode='html'
                    #     ) if
                    # message['link'] != '' or message['id'] < 0 else InputTextMessageContent(
                    #     '/locate {}'.format(message['id']))
                    input_message_content=InputTextMessageContent('/portal {} {}'.format(message.chat_id, message.id)) if message.id>0 else InputTextMessageContent(
                        # '{}<a href="{}">「From {}」</a>'.format(html.escape(eff_text), message['link'], message.from_user.name),parse_mode='html'
                        '{}<a>「From {}」</a>'.format(html.escape(eff_text), message.from_user.full_name),parse_mode='html'
                    ),
                )
            )

        # Telegram must not serve these results from its cache to users who may not search.
        await update.inline_query.answer(results, is_personal=True, cache_time=0)


async def _iwaku_locate_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:

    msg = update.effective_message
    if not msg.via_bot: return
    if not context: pass

    commands = msg.text.strip().split(" ")
    logger.debug(commands)

    if commands[0].startswith(__LOCATE_COMMAND__):
        bot = update.get_bot()

        # Quote only what this bot's own search offers, and only for those who may search.
        if msg.via_bot.id != bot.id: return
        target = _LOCATE_PATTERN.fullmatch(msg.text.strip())
        if not target: return
        chat_id, message_id = map(int, target.groups())
        if chat_id not in (mob.GROUP_ID, _exported_group_id(mob.GROUP_ID)): return
        if not await _may_locate(bot, msg): return

        try:
            await asyncio.gather(
                update.message.delete(),
                bot.send_message(
                    chat_id=msg.chat_id,
                    text=markdownify(f"^ (by [{msg.from_user.full_name}](tg://user?id={msg.from_user.id}))"),
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_parameters=ReplyParameters(chat_id=mob.GROUP_ID, message_id=message_id)
                ),
            )
        except:
            pass

    else:
        await _megaphone_callback(update, context)
