-- tune25 Tunes Music community catalogue (Supabase)
-- Run this entire file in Supabase SQL Editor for a new project.
-- Configure the desktop app with the Project URL and PUBLIC anon key only.
-- Never place a service_role key in the desktop application.

create extension if not exists pgcrypto;

create table if not exists public.public_songs (
  id uuid primary key default gen_random_uuid(),
  title text not null,
  artist text not null default 'Unknown artist',
  album text not null default '',
  cover_url text,
  audio_path text not null,
  fingerprint text not null unique,
  submitted_by uuid not null references auth.users(id) on delete cascade,
  is_first_submission boolean not null default true,
  approved boolean not null default true,
  stream_count bigint not null default 0 check (stream_count >= 0),
  created_at timestamptz not null default now()
);

create table if not exists public.song_favourites (
  song_id uuid not null references public.public_songs(id) on delete cascade,
  user_id uuid not null references auth.users(id) on delete cascade,
  created_at timestamptz not null default now(),
  primary key (song_id, user_id)
);

create table if not exists public.song_stream_events (
  id uuid primary key default gen_random_uuid(),
  song_id uuid not null references public.public_songs(id) on delete cascade,
  user_id uuid not null references auth.users(id) on delete cascade,
  created_at timestamptz not null default now()
);

create index if not exists public_songs_created_idx on public.public_songs (created_at desc);
create index if not exists public_songs_streams_idx on public.public_songs (stream_count desc);
create index if not exists song_favourites_user_idx on public.song_favourites (user_id);
create index if not exists song_stream_events_song_idx on public.song_stream_events (song_id);

alter table public.public_songs enable row level security;
alter table public.song_favourites enable row level security;
alter table public.song_stream_events enable row level security;

drop policy if exists "Anyone can browse approved songs" on public.public_songs;
create policy "Anyone can browse approved songs"
on public.public_songs for select
to anon, authenticated using (approved = true);

drop policy if exists "Signed-in users submit songs as themselves" on public.public_songs;
create policy "Signed-in users submit songs as themselves"
on public.public_songs for insert
to authenticated with check (auth.uid() = submitted_by and approved = true and stream_count = 0);

drop policy if exists "Users can see their own favourites" on public.song_favourites;
create policy "Users can see their own favourites"
on public.song_favourites for select
to authenticated using (auth.uid() = user_id);

drop policy if exists "Users can favourite songs as themselves" on public.song_favourites;
create policy "Users can favourite songs as themselves"
on public.song_favourites for insert
to authenticated with check (auth.uid() = user_id);

drop policy if exists "Users can remove their own favourites" on public.song_favourites;
create policy "Users can remove their own favourites"
on public.song_favourites for delete
to authenticated using (auth.uid() = user_id);

drop policy if exists "Users can read their own stream events" on public.song_stream_events;
create policy "Users can read their own stream events"
on public.song_stream_events for select
to authenticated using (auth.uid() = user_id);

-- Atomically record a stream. The player should call this only after audio
-- has actually played for a meaningful interval, not merely when a row is opened.
create or replace function public.record_song_stream(p_song_id uuid)
returns bigint
language plpgsql
security definer
set search_path = public
as $$
declare
  new_total bigint;
begin
  if auth.uid() is null then
    raise exception 'Sign in to record a stream';
  end if;

  insert into public.song_stream_events(song_id, user_id)
  select id, auth.uid()
  from public.public_songs
  where id = p_song_id and approved = true;

  if not found then
    raise exception 'Song not found';
  end if;

  update public.public_songs
  set stream_count = stream_count + 1
  where id = p_song_id
  returning stream_count into new_total;

  return new_total;
end;
$$;

revoke all on function public.record_song_stream(uuid) from public;
grant execute on function public.record_song_stream(uuid) to authenticated;

-- Favourites are unique per signed-in user and song. Counts can be queried
-- with a grouped count over song_favourites; never trust client-supplied totals.

-- Create a PUBLIC storage bucket for approved community audio.
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('tunes-music', 'tunes-music', true, 524288000,
        array['audio/mpeg','audio/ogg','audio/wav','audio/flac','audio/mp4'])
on conflict (id) do update set public = true;

drop policy if exists "Anyone can stream community audio" on storage.objects;
create policy "Anyone can stream community audio"
on storage.objects for select
to anon, authenticated using (bucket_id = 'tunes-music');

drop policy if exists "Signed-in users upload their own community audio" on storage.objects;
create policy "Signed-in users upload their own community audio"
on storage.objects for insert
to authenticated with check (
  bucket_id = 'tunes-music'
  and (storage.foldername(name))[1] = auth.uid()::text
);

-- Public read model: aggregate favourites without exposing individual users.
create or replace view public.tunes_catalogue
with (security_invoker = false)
as
select
  s.id, s.title, s.artist, s.album, s.cover_url, s.audio_path,
  s.fingerprint, s.submitted_by, s.is_first_submission,
  s.stream_count, s.created_at,
  count(f.user_id)::bigint as favourite_count
from public.public_songs s
left join public.song_favourites f on f.song_id = s.id
where s.approved = true
group by s.id;

grant select on public.tunes_catalogue to anon, authenticated;
