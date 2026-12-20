# New and changed endpoints

The endpoints, fields and events added in the latest round of fixes. Paths are
relative to `/api/v2/`. Responses use the standard envelope described in
[response-format.md](response-format.md); list endpoints are paginated with
`?page=` and `?page_size=` unless noted.

Auth: **Bearer** means `Authorization: Bearer <access token>` is required.

| Area | Method & path | Auth |
| --- | --- | --- |
| Referrals | `GET accounts/me/referrals/` | Bearer |
| Blocking | `POST social/block/<user_id>/` | Bearer |
| Blocking | `POST social/unblock/<user_id>/` | Bearer |
| Blocking | `GET accounts/me/blocked/` | Bearer |
| Scheduled posts | `GET social/posts/scheduled/` | Bearer |
| Poll likes | `POST polls/<poll_id>/like/` | Bearer |
| Poll likes | `GET polls/<poll_id>/likes/` | Optional |
| Poll shares | `POST polls/<poll_id>/share/` | Bearer |
| Calls (WebSocket) | `call.mute_toggle` | WS session |

---

## Referrals

### `GET accounts/me/referrals/`

Users who signed up with the caller's referral code, newest first.

```json
{
  "id": "5b0c…",
  "username": "ada",
  "display_name": "Ada L.",
  "avatar": "https://cdn…/a.jpg",
  "is_verified": false,
  "reward_granted": true,
  "referred_at": "2026-12-20T09:14:02Z"
}
```

**Sign-up change:** `referral_code` on `POST accounts/auth/register/` now
actually links the new user to the referrer when they verify their OTP. The code
is case-insensitive and surrounding spaces are ignored. An unknown code still
returns `404 referrer_not_found` at registration.

---

## Blocking

Blocking removes any follow between the two users, in both directions. Neither
user can follow the other until the block is lifted.

### `POST social/block/<user_id>/`

| Status | When |
| --- | --- |
| `201` | User blocked. |
| `200` | Already blocked (no change). |
| `400` | Trying to block yourself. |
| `404` | User not found. |

### `POST social/unblock/<user_id>/`

`200` on success, `404` if you had not blocked that user.

### `GET accounts/me/blocked/`

Accounts the caller has blocked, newest first.

```json
{
  "id": "9e1d…",
  "username": "spammer",
  "display_name": "",
  "avatar": null,
  "is_verified": false,
  "blocked_at": "2026-12-20T10:01:44Z"
}
```

**Follow change:** `POST social/follow/<user_id>/` returns `400 You cannot
follow this user.` when either side has blocked the other.

> Blocking currently affects following only. Blocked users are not yet hidden
> from feeds, search, profiles or chat.

---

## Scheduled posts

### Creating a scheduled post

`POST social/posts/` accepts an optional `publish_at`:

```json
{
  "body": "Launch day!",
  "publish_at": "2026-12-24T09:00:00+01:00"
}
```

- ISO 8601 **with a timezone offset**.
- Must be in the future and at most 365 days ahead. Up to 60 seconds in the
  past is treated as "publish now" (clock skew).
- Omit it, or send `null`, to publish immediately.
- Reshares (`reshare_of`) cannot be scheduled.

A scheduled post is visible only to its author until it publishes. Others get
`404` on its detail page and cannot like, comment on or reshare it. Followers
are notified and the live `post.new` event is sent **when it publishes**, not
when it is created. Posts go out within about a minute of `publish_at`.

On publish, `created_at` is reset to the publish time so the post appears at the
top of feeds.

### `GET social/posts/scheduled/`

The caller's own scheduled posts, soonest first. Same item shape as the feed.

### Rescheduling, publishing now, cancelling

| Action | Request |
| --- | --- |
| Move to a new time | `PATCH social/posts/<id>/` `{"publish_at": "<new time>"}` |
| Publish right away | `PATCH social/posts/<id>/` `{"publish_at": null}` |
| Cancel | `DELETE social/posts/<id>/` |

Other fields (e.g. `body`) can be sent in the same `PATCH`. Sending
`publish_at` for an already-published post returns `400`.

### New fields on posts

| Field | Type | Notes |
| --- | --- | --- |
| `is_published` | bool | `false` while scheduled. |
| `publish_at` | datetime \| null | The scheduled time; `null` for normal posts. |

### Posts without text

`POST social/posts/` now accepts an empty or missing `body` when the post has
`media_ids` (or is a reshare). A post with no text, no media and no reshare
returns `400`: `{"body": ["Add some text, media, or reshare a post."]}`.

---

## Polls

### `POST polls/<poll_id>/like/`

Toggles the caller's like. The poll author is notified (notification type
`poll_liked`) and viewers subscribed to the poll receive a live event.

```json
{ "liked": true, "likes_count": 12 }
```

Live event on the poll's WebSocket group:

```json
{
  "type": "poll_event",
  "event": "poll.like_update",
  "poll_id": "…",
  "action": "liked",
  "user_id": "…",
  "username": "ada",
  "likes_count": 12
}
```

### `GET polls/<poll_id>/likes/`

Who liked the poll, newest first. Each item: `{ "id", "user": {…}, "created_at" }`.

### `POST polls/<poll_id>/share/`

Records a share and returns the link to send.

```json
{ "share_url": "https://2geda.net/polls/<poll_id>", "shares_count": 4 }
```

### New fields on polls

Returned by poll list, detail and create responses.

| Field | Type | Notes |
| --- | --- | --- |
| `likes_count` | int | |
| `shares_count` | int | |
| `is_liked` | bool | `false` for anonymous users. |
| `share_url` | string | Always present; no need to call `share/` just to get it. |
| `media_id` | uuid \| null | |
| `media_mime_type` | string \| null | e.g. `audio/mp4`. |
| `media_duration_seconds` | number \| null | For voice notes / video. |

### Voice notes as poll media

Upload the recording with the media endpoints, then pass its id as `media_id`
when creating or updating the poll. These extensions are now accepted as audio:
`.mp3 .m4a .aac .wav .ogg .oga .opus .flac .amr .awb .3gpp .3ga .caf .weba`.
`.webm` and `.3gp` are still classed as **video**, so record voice notes as
`.m4a` where possible.

---

## Search

`GET search/?q=…&types=…` has two new types:

| Type | Matches | Item shape |
| --- | --- | --- |
| `events` | Published, public events by title, description, venue, location, category or seller. Sellers also see their own drafts. | Event summary (`id`, `title`, `starts_at`, `location`, `cover_image`, …) |
| `hashtags` | Tags in visible posts that start with the query. `#dance` and `dance` both work. | `{ "tag": "dance", "hashtag": "#dance", "posts_count": 14, "last_used_at": "…" }` |

Other changes:

- **Partial words match**, e.g. `danc` finds "dancing" and `choreo` finds
  "choreographer".
- Results are cached for **60 seconds** (was about 3.5 days), so new posts show
  up quickly.
- Fixed: searching while logged in used to return `500`.

`GET search/types/` lists the new types.

---

## Events and tickets

`POST tickets/events/` no longer requires an approved seller account. Any
logged-in user can create an event; a seller profile is created for them
automatically. Suspended sellers still get `403 seller_suspended`.

Payout requests still require an approved seller (KYC).

---

## Calls: mute / unmute (WebSocket)

Sent on the chat WebSocket when the caller mutes or unmutes their microphone.

**Client → server**

```json
{ "type": "call.mute_toggle", "peer_id": "<other user id>", "muted": true, "call_id": "<optional>" }
```

**Server → the other participant**

```json
{ "type": "mute_toggle", "user_id": "<who toggled>", "muted": true, "call_id": "<as sent or null>" }
```

Errors returned to the sender:

| `code` | When |
| --- | --- |
| `missing_call_params` | `peer_id` missing, or `muted` is not `true` / `false`. |
| `not_allowed` | The two users do not share an active conversation. |

---

## Media uploads

- Audio limit raised from 50 MB to **100 MB**. Video stays at 500 MB, images
  10 MB, documents 20 MB.
- `POST medias/upload/` now rejects an oversized file immediately with `400`
  (e.g. `File exceeds 100 MB limit for audio files`) instead of accepting it and
  failing later.
- For large videos, prefer the presigned flow
  (`POST medias/presigned-url/`, upload straight to storage, then
  `POST medias/<id>/confirm-upload/`). It does not pass the file through the API
  server.
