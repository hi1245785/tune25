# Tunes Music — Supabase setup

This creates the shared catalogue foundation for tune25. It is separate from each
person's private local library.

## 1. Create the Supabase project

Create a project at https://supabase.com/. In **Project Settings → API**, copy:

- Project URL
- The **publishable / anon** public key

Do not use or share the `service_role` secret key in a desktop app.

## 2. Create the database and audio bucket

Open **SQL Editor → New query**, paste the complete contents of
`tunes_music_setup.sql`, and run it.

The script creates:

- `public_songs`: one canonical record per song fingerprint, including the
  original submitter, audio object path, total streams and first-submission flag.
- `song_favourites`: one favourite per signed-in user per song.
- `song_stream_events` and `record_song_stream(uuid)`: server-side stream
  counting, called only after meaningful playback.
- `tunes_catalogue`: a public read view with favourite totals.
- The public `tunes-music` Storage bucket, with authenticated uploads scoped
  to each user's folder.

The unique `fingerprint` constraint ensures only the first accepted upload of
the same audio fingerprint creates the catalogue record. That record belongs
to the first submitter; later users find and favourite it instead of uploading
another copy.

## 3. Authentication and app connection

The desktop app still needs its Supabase connection settings and sign-in flow
wired in. Send the Project URL and the publishable / anon public key to the
developer working on tune25 integration. Never send a service-role secret.

Before community submissions are enabled, tune25 must ask the user to confirm
they have permission to share the selected audio. It must not automatically
upload a person's entire local music library.

## 4. Stream tiers

The app's intended display thresholds are:

| Total streams | Tier | #1 pill |
|---:|---|---|
| 0–9,999 | Common | Green |
| 10,000–99,999 | Cool | Blue |
| 100,000–999,999 | Rare | Purple |
| 1,000,000–9,999,999 | Epic | Pink |
| 10,000,000+ | Legendary | Gold |

Only the original accepted submitter gets the #1 marker. Stream totals must come
from the shared database, not local playback guesses or YouTube view counts.

## Important current status

This setup file is the database foundation, not a claim that cloud features are
already live in the desktop player. The app still needs the project URL/key,
authentication UI, upload/stream playback integration, favourite actions, and
the Tunes Music sidebar channel connected and tested.
