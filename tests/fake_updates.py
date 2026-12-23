"""Updates of every kind that Telegram has, as it describes them, many with odd content."""

from fake_telegram import ADMIN, BOT, GROUP, MEMBER, PRIVATE_CHAT, message


DATE = 1577836800
CHANNEL = {"id": -1008888888888, "type": "channel", "title": "Channel", "username": "whales"}
OTHER_BOT = {"id": 654321, "is_bot": True, "first_name": "Other", "username": "other_bot"}
# The placeholders that Telegram names as senders if somebody writes as the group or as a channel.
AS_GROUP = {"sender": {"id": 1087968824, "is_bot": True, "first_name": "Group"}, "sender_chat": GROUP}
AS_CHANNEL = {"sender": {"id": 136817688, "is_bot": True, "first_name": "Channel"}, "sender_chat": CHANNEL}
# A user who deleted the account
NOBODY = {"id": 44, "is_bot": False, "first_name": ""}

FILE = {"file_id": "documents/file_1.png", "file_unique_id": "1"}
PICTURE = {**FILE, "width": 90, "height": 90}
CLIP = {**PICTURE, "duration": 3}
PHOTO = {"photo": [PICTURE, {**PICTURE, "width": 1280, "height": 1280}]}
PLACE = {"latitude": 1.5, "longitude": 2.5}
POLL = {
    "id": "1", "question": "天气？", "options": [{"text": "好", "voter_count": 1, "persistent_id": "1"}],
    "total_voter_count": 1, "is_closed": False, "is_anonymous": True, "type": "regular",
    "allows_multiple_answers": False, "allows_revoting": True, "members_only": False,
}
ORIGINS = [
    {"type": "user", "date": DATE, "sender_user": MEMBER},
    {"type": "hidden_user", "date": DATE, "sender_user_name": "小红 <3"},
    {"type": "chat", "date": DATE, "sender_chat": GROUP, "author_signature": "Boss"},
    {"type": "channel", "date": DATE, "chat": CHANNEL, "message_id": 5},
]
INACCESSIBLE = {"chat": GROUP, "message_id": 5, "date": 0}
ANSWER_ID = 900  # that of every message from the bot, so this is always its last one

TEXTS = [
    {"text": text} for text in [
        "今天天气很好", "天气 whale " * 400, "\u202e\0 👩‍👩‍👧 <b>&amp; *_[]()~`", " \n ", "/", "/ ", "//", "/@whale_bot",
        "/start", "/help", "/help@other_bot", "/unknown 天气", "天气 /help",
        "/openai", "/openai 天气", "/openai@whale_bot 天气", "/openai long", "/gpt 天气", "/gemini 天气", "/gemini long",
        "/openai fail", "/gpt fail", "/gemini fail", "/gemini picture",
        "/saucenao", "/拍", "/拍 一下", "/拍\n一下", "/ 拍", "/portal", f"/portal {GROUP["id"]} 7",
    ]
]
MEDIA = [
    PHOTO, {"video": CLIP}, {"animation": CLIP, "document": FILE}, {"audio": {**FILE, "duration": 3}},
    {"voice": {**FILE, "duration": 3}}, {"document": FILE},
]
CAPTIONS = [
    {**media, "caption": caption} for media in MEDIA
    for caption in ["今天天气很好", "/saucenao", "/openai 天气", "/gpt 天气", "/gemini 天气", "/拍 一下", "/unknown"]
]
REPLIES = [
    {"text": text, **reply}
    for text in ["/拍 一下", "/saucenao", "/openai 天气", "/gpt 天气", "/gemini 天气"]
    for reply in [
        {"reply_to_message": message("你好", sender=MEMBER)},
        {"reply_to_message": message("an answer", message_id=ANSWER_ID, sender=BOT)},  # which this command has just given
        {"reply_to_message": message("你好", sender=None)},
        {"reply_to_message": message("你好", **AS_CHANNEL)},
        {"reply_to_message": message(sender=NOBODY, **PHOTO)},
        {"reply_to_message": message(new_chat_title="Whales")},
        {"reply_to_story": {"chat": CHANNEL, "id": 1}},
        *[{"external_reply": {"origin": origin}} for origin in ORIGINS],
    ]
]
SENDERS = [
    {"text": text, **sender}
    for text in ["今天天气很好", "/help", "/openai 天气", "/拍 一下", f"/portal {GROUP["id"]} 7"]
    for sender in [
        {"sender": MEMBER}, {"sender": NOBODY}, {"sender": None}, {"sender": OTHER_BOT}, AS_GROUP, AS_CHANNEL,
        {"via_bot": BOT}, {"via_bot": OTHER_BOT}, *[{"forward_origin": origin} for origin in ORIGINS],
    ]
]
WITHOUT_TEXT = [
    {}, *MEDIA, {"video_note": {**FILE, "length": 9, "duration": 3}},
    {"sticker": {**PICTURE, "type": "regular", "is_animated": False, "is_video": False}},
    {"contact": {"phone_number": "1", "first_name": "A"}}, {"dice": {"emoji": "🎲", "value": 6}},
    {"game": {"title": "Game", "description": "", "photo": [PICTURE]}}, {"poll": POLL}, {"location": PLACE},
    {"venue": {"location": PLACE, "title": "Sea", "address": ""}}, {"story": {"chat": CHANNEL, "id": 1}},
    {"new_chat_members": [MEMBER, OTHER_BOT]}, {"left_chat_member": BOT}, {"new_chat_title": "Whales"},
    {"new_chat_photo": [PICTURE]}, {"delete_chat_photo": True}, {"group_chat_created": True},
    {"message_auto_delete_timer_changed": {"message_auto_delete_time": 9}}, {"migrate_to_chat_id": GROUP["id"]},
    {"pinned_message": message("hi")}, {"pinned_message": INACCESSIBLE}, {"connected_website": "example.com"},
    {"forum_topic_created": {"name": "Topic", "icon_color": 1}, "is_topic_message": True, "message_thread_id": 5},
    {"video_chat_started": {}}, {"video_chat_ended": {"duration": 9}}, {"web_app_data": {"data": "{}", "button_text": ""}},
    {"users_shared": {"request_id": 1, "users": [{"user_id": 43}]}}, {"boost_added": {"boost_count": 1}},
    {"successful_payment": {
        "currency": "XTR", "total_amount": 1, "invoice_payload": "", "telegram_payment_charge_id": "1",
        "provider_payment_charge_id": "1",
    }},
]
MESSAGES = [*TEXTS, *CAPTIONS, *REPLIES, *SENDERS, *WITHOUT_TEXT]

IN_CHANNEL = {"chat": CHANNEL, "sender": None, "sender_chat": CHANNEL}
BUSINESS = {"chat": PRIVATE_CHAT, "business_connection_id": "1"}
GUEST = {"guest_query_id": "1", "guest_bot_caller_user": MEMBER}
EDITED = {"edit_date": DATE + 9}

_as_member = {"user": MEMBER, "status": "member"}
_as_guest = {"user": MEMBER, "status": "left"}
_gift = {"source": "gift_code", "user": MEMBER}
_change = {"chat": GROUP, "from": ADMIN, "date": DATE, "old_chat_member": _as_member, "new_chat_member": _as_guest}
_thumb = {"type": "emoji", "emoji": "👍"}
_press = {"id": "1", "from": MEMBER, "chat_instance": "1"}
_reaction = {"chat": GROUP, "message_id": 5, "date": DATE, "old_reaction": [], "new_reaction": [_thumb]}

# Every kind of update, with contents for it.
UPDATES = {
    "message": [message(**content) for content in MESSAGES] + [
        message(**{**content, "chat": PRIVATE_CHAT}) for content in MESSAGES
    ],
    "edited_message": [message(**content, **EDITED) for content in MESSAGES],
    "channel_post": [message(**{**content, **IN_CHANNEL}) for content in MESSAGES],
    "edited_channel_post": [message(**{**content, **IN_CHANNEL, **EDITED}) for content in MESSAGES],
    "business_message": [message(**{**content, **BUSINESS}) for content in MESSAGES],
    "edited_business_message": [message(**{**content, **BUSINESS, **EDITED}) for content in MESSAGES],
    "guest_message": [message(**{**content, **GUEST}) for content in MESSAGES],
    "deleted_business_messages": [{"business_connection_id": "1", "chat": PRIVATE_CHAT, "message_ids": [5, 6]}],
    "business_connection": [
        {"id": "1", "user": ADMIN, "user_chat_id": ADMIN["id"], "date": DATE, "is_enabled": is_enabled}
        for is_enabled in [True, False]
    ],
    "inline_query": [
        {"id": "1", "from": sender, "query": query, "offset": ""}
        for sender in [ADMIN, MEMBER, NOBODY] for query in ["", " ", "天气", "天气 2", "whale 天气", "<b>", "!", "天气" * 128]
    ],
    "chosen_inline_result": [
        {"result_id": "info", "from": ADMIN, "query": ""},
        {"result_id": "7", "from": MEMBER, "query": "天气", "location": PLACE, "inline_message_id": "1"},
    ],
    "callback_query": [
        {**_press, "message": message("hi"), "data": "x"}, {**_press, "message": INACCESSIBLE, "data": "x"},
        {**_press, "inline_message_id": "1", "game_short_name": "game"},
    ],
    "shipping_query": [{
        "id": "1", "from": MEMBER, "invoice_payload": "", "shipping_address": {
            "country_code": "CN", "state": "", "city": "", "street_line1": "", "street_line2": "", "post_code": "",
        },
    }],
    "pre_checkout_query": [{"id": "1", "from": MEMBER, "currency": "XTR", "total_amount": 1, "invoice_payload": ""}],
    "purchased_paid_media": [{"from": MEMBER, "paid_media_payload": ""}],
    "poll": [POLL],
    "poll_answer": [
        {"poll_id": "1", "user": MEMBER, "option_ids": [0], "option_persistent_ids": ["1"]},
        {"poll_id": "1", "voter_chat": CHANNEL, "option_ids": [], "option_persistent_ids": []},
    ],
    "my_chat_member": [_change, {**_change, "chat": PRIVATE_CHAT, "from": MEMBER}],
    "chat_member": [_change],
    "chat_join_request": [{"chat": GROUP, "from": MEMBER, "user_chat_id": MEMBER["id"], "date": DATE}],
    "message_reaction": [{**_reaction, "user": MEMBER}, {**_reaction, "actor_chat": GROUP}],
    "message_reaction_count": [
        {"chat": CHANNEL, "message_id": 5, "date": DATE, "reactions": [{"type": _thumb, "total_count": 2}]},
    ],
    "chat_boost": [
        {"chat": CHANNEL, "boost": {"boost_id": "1", "add_date": DATE, "expiration_date": DATE + 9, "source": _gift}},
    ],
    "removed_chat_boost": [{"chat": CHANNEL, "boost_id": "1", "remove_date": DATE, "source": _gift}],
    "managed_bot": [{"user": MEMBER, "bot": OTHER_BOT}],
}
