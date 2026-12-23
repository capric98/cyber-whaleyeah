-- One spelling: Unicode NFKC, case folding, and Wi-Fi = wifi, GPT-4 = GPT 4 = gpt4, B 站 = b站.
--
-- The table and its index keep the results of this function and the next one. A later schema file that replaces one of them also
-- has to say ALTER TABLE messages ALTER COLUMN spelling SET EXPRESSION AS (search_text(text)), which computes all of them anew.
-- Otherwise the search no longer finds the messages that are already stored.
CREATE FUNCTION search_text(value text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN regexp_replace(casefold(normalize(value, NFKC) COLLATE pg_unicode_fast),
    '(?<=[a-z])-(?=[a-z])'
    '|(?<=[a-z])[ _-](?=[0-9])|(?<=[0-9])[ _-](?=[a-z])'
    '|(?<=[0-9a-z]) (?=[^\u0001-\u007f])|(?<=[^\u0001-\u007f]) (?=[0-9a-z])', '', 'g');

-- What the index holds: every two neighbouring characters without a blank, and every single character outside ASCII.
CREATE FUNCTION search_keys(value text) RETURNS text[]
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN ARRAY(
    SELECT DISTINCT key
    FROM (
        SELECT c, c || lead(c) OVER (ORDER BY n)
        FROM string_to_table(search_text(value) COLLATE pg_unicode_fast, NULL) WITH ORDINALITY AS characters (c, n)
    ) AS neighbours (one, two)
    CROSS JOIN LATERAL unnest(ARRAY[one, two]) AS keys (key)
    WHERE key !~ '\s|^[\u0001-\u007f]$'
    ORDER BY key
);

-- One row per message that can be searched.
CREATE TABLE messages (
    chat_id     bigint      NOT NULL,  -- as in the Bot API, such as -1001145141919
    message_id  bigint      NOT NULL,  -- negative: from before the group became a supergroup
    sender_id   bigint      NOT NULL,
    sender_name text        NOT NULL,
    sent_at     timestamptz NOT NULL,
    edited_at   timestamptz NOT NULL,  -- '-infinity' if the message was never edited
    recorded    boolean     NOT NULL,  -- true: the bot saw this version; false: it comes from an export
    revision    bigint      NOT NULL,  -- update id of a recorded version, number of the import of an imported one
    kind        text        NOT NULL CHECK (kind IN ('text', 'photo', 'video', 'animation', 'audio', 'voice', 'document', 'other')),
    text        text        NOT NULL,  -- text or caption; empty if an edit left nothing to search
    spelling    text        NOT NULL GENERATED ALWAYS AS (search_text(text)) STORED,  -- a search compares it with thousands of candidates
    PRIMARY KEY (chat_id, message_id)
);
-- Without fastupdate, new messages go right into the index. Otherwise they wait in a list, which every search reads from
-- beginning to end, once for each of its lists of keys.
CREATE INDEX messages_search ON messages USING gin (search_keys(text)) WITH (fastupdate = off);
CREATE INDEX messages_newest ON messages (chat_id, sent_at DESC, message_id DESC);

-- What Telegram sent, for recorded messages only. In a table of its own, so that searches read short rows.
CREATE TABLE message_originals (
    chat_id     bigint      NOT NULL,
    message_id  bigint      NOT NULL,
    edited_at   timestamptz NOT NULL,
    revision    bigint      NOT NULL,
    data        json        NOT NULL,  -- not jsonb, which rejects \u0000 and unpaired surrogates
    PRIMARY KEY (chat_id, message_id),
    FOREIGN KEY (chat_id, message_id) REFERENCES messages ON DELETE CASCADE
);

CREATE SEQUENCE import_number;

-- One value per feature and key, such as the last stream announced for a room in a chat.
CREATE TABLE feature_state (
    feature     text  NOT NULL,
    key         text  NOT NULL,
    value       jsonb NOT NULL,
    PRIMARY KEY (feature, key)
);
