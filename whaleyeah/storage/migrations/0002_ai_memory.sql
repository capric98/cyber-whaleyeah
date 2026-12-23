-- One row per remembered answer of an AI service. Each command keeps its newest memory_size rows.
CREATE TABLE ai_memory (
    chat_id     bigint      NOT NULL,
    message_id  bigint      NOT NULL,  -- the first message that delivered the answer
    command     text        NOT NULL,  -- the first of its names when it answered
    provider    text        NOT NULL,  -- format and service address; if either changes, the conversation ends
    created_at  timestamptz NOT NULL DEFAULT now(),
    items       json        NOT NULL,  -- the whole conversation up to this answer; jsonb rejects \u0000 and unpaired surrogates
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX ai_memory_newest ON ai_memory (command, created_at DESC);
