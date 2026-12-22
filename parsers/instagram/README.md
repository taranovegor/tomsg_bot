# Instagram Parser

Extracts photos and videos (posts, reels, carousels) from an Instagram link, with caption and
author.

## Supported links
- `https://instagram.com/p/<id>/`
- `https://instagram.com/reel(s)/<id>/`
- `https://instagram.com/share/<id>/`

## Data source
The [InstaFix](https://github.com/Wikidepia/InstaFix) mirror `eeinstagram.com`. It answers only
link-preview bots, so the parser sends a Telegram bot User-Agent.
- `/p/<id>/` gives the caption and the author name.
- `/videos/<id>/<n>` gives slide `n`. The mirror serves the picture for a photo
  slide, so the `Content-Type` tells photos from videos. The parser reads slides from 1 until the
  mirror returns an empty body, up to 20.
- `/images/<id>/<n>` gives the photo URL and the video thumbnail.

If the mirror does not know the post, the parser reads the Instagram embed page
(`instagram.com/p/<id>/embed/captioned/`). Its JSON holds video and photo URLs, caption, author and
like and comment counters. The mirror does not give the counters.

If the embed page has no data, the parser asks `kkinstagram.com/p/<id>/`. It redirects a preview
bot to the media file. The parser takes the file URL. This gives one video or photo, no caption.

If that fails too, the parser asks `zzinstagram.com/reel/<id>/` up to 3 times. It is a pool of
InstaFix backends, and some of them give the video file in `og:video`.

A `share/` link is opened once to find the post it redirects to.

## Configuration
None. The parser uses the common parser timeout.

## Registration
`@register("instagram")` → service key `parser_instagram`.

## Notes & limitations
- The mirror is a third-party service. If it stops answering, the parser uses the embed page, then `kkinstagram.com`, then `zzinstagram.com`.
- If all four fail and the embed page shows the cover of a hidden video, the parser returns the cover as a photo.
- If there is no cover either, the parser raises `ParseError`.
- Neither source gives a publish date.
