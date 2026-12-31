---
name: word-timestamps
description: Time the words in a recording of English, Spanish or Japanese speech with Olign. Use when the user wants to know when words are spoken, wants subtitles or captions timed, asks where a speaker paused or hesitated, needs phone timings, or wants to find a moment in a long recording. Covers sending the recording, reading the reply, long recordings and common recipes.
---

# Word timestamps with Olign

Olign times every word of a recording of speech in English (US or UK), Spanish or Japanese. It returns when each word starts and ends in seconds, a 0 to 100 confidence score for each word's timing, the pauses and the phrases between them. Phone timings come on request.

## Before you call align

- **The recording must be at a public https URL.** Any common audio format works, up to 100 MB and 3 hours. The server downloads it once and does not keep it. If the user only has a local file, ask them for a link they can share. Don't invent one.
- **Send the transcript when there is one.** Olign then places exactly those words in the audio. Without a transcript, Olign transcribes an English recording first. For a long transcript, pass `transcript_url` instead.
- **Set the language.** Pass `language: "es"` for Spanish or `"ja"` for Japanese. English is the default. Olign does not check the language, so a wrong one gives wrong times. Spanish and Japanese need the transcript, and the recording can be at most 5 minutes. Write Japanese without spaces and its numbers in kanji. For any other language, tell the user Olign doesn't handle it before calling.
- **Each call is billed** to the user's Olign account by the second of audio, at least 10 seconds per recording. Sending the same recording with the same options again within 24 hours returns the first job and is not billed twice. If the user says the recording is long, mention that it is billed by its length.

## Options worth choosing

| Option | Use it when |
|---|---|
| `timestamps: "phone"` | The user needs the timing of individual sounds, such as for pronunciation or phonetics work. It costs twice a word job, so ask for it only then. |
| `word_edges: "audible"` | Subtitles, captions or dubbing on a clean recording. Words are timed as a listener hears them, and silences and breaths stay outside them. In noise or music it changes little. |
| `align_untranscribed: true` | The transcript is a script, but the speaker added fillers or repeated words. Those words come back marked `untranscribed`. English only. |
| `detail: "summary"` | You only need the overview first: word count, the span of speech and the five lowest-scored words. |

## Reading the reply

- `summary` has the counts, `speech` (first and last spoken time) and `lowest_scores`.
- `result.words` lists each word with `begin`, `end` and `score`.
- `result.pauses` lists the silences, each with `begin` and `end`.
- `result.phrases` lists the stretches between pauses. Each has `begin`, `end` and `words`, the indexes of its first and last word.
- **The score is timing confidence, not a pronunciation grade.** A low score means the time is worth a second look. Never present it as how well the speaker spoke. Spanish and Japanese scores run lower than English ones, so compare words within one recording.

## Long recordings

- A short clip comes back in about a second. A long one takes about 0.14 times its length.
- If the reply has `state: "running"`, it also has a `job_id` and `retry_after_s`. Wait about that long, then call `get_alignment` with the `job_id`. Don't call it in a tight loop.
- A reply too big for one message comes back with `truncated`. It says what window size fits. Call `get_alignment` again with `from_s` and `to_s` for each window. Fetching again is not billed.

## Recipes

### Subtitles or captions as SRT

1. Align with the transcript and `word_edges: "audible"`.
2. Make one cue per phrase. Split a phrase longer than about 7 seconds or 84 characters at the word nearest its middle.
3. Use the first word's `begin` and the last word's `end` as the cue times, written as `HH:MM:SS,mmm`.

### Pauses and hesitations

- List the pauses longer than the threshold the user asks for, 0.5 seconds by default, with their times.
- Mention the lowest-scored words near those pauses, since the speaker may have hesitated there.

### Find a moment

- Search `result.words` for the phrase the user describes, and give its start time.
- For a long recording, ask for the summary first, then read windows with `from_s` and `to_s`.
