create table if not exists reels (
  id bigserial primary key,
  topic text not null,
  topic_key text,
  score real,
  sources jsonb,
  script text,
  audio_url text,
  video_url text,
  caption text,
  status text not null default 'idea',
  publish_at timestamptz,
  container_id text,
  media_id text,
  error text,
  created_at timestamptz not null default now()
);
-- if you already created the table earlier, these add the new columns:
alter table reels add column if not exists topic_key text;
alter table reels add column if not exists score real;
