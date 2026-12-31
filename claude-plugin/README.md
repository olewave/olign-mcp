# Olign for Claude

Olign gives Claude word and phone timestamps for speech in English, Spanish and Japanese. Give Claude a recording and its transcript. For English, the transcript is optional. Olign returns when each word starts and ends, a confidence score for each time, the pauses and the phrases. Use it to time subtitles, find where a learner hesitated, check a voice agent's turns or find a moment in a long recording.

## What the plugin contains

- **The Olign MCP server.** The plugin connects Claude to `https://api.olewave.com/olign/mcp`, Olewave's hosted server. It offers two tools. `align` starts an alignment and is billed. `get_alignment` fetches a finished one for free.
- **The word-timestamps skill.** It tells Claude how to send a recording, which options to pick, how to read the reply and how to make subtitles from it.

The plugin runs nothing on your computer.

## What it sends and where

- Claude sends the server the recording's https URL, the transcript if you give one, and the options.
- The server downloads the recording once and sends it to the Olign API, also run by Olewave. It keeps none of the audio.
- Results stay on the server for 24 hours, so Claude can fetch them again.
- Olewave's [Data and privacy](https://developers.olewave.com/help/privacy/) page has the details.

## What you need

- An Olign account and an API key from [dashboard.olewave.com](https://dashboard.olewave.com). Each alignment uses credits from that account, by the second of audio.
- The first time Claude uses the server, an Olign sign-in page opens. Paste your API key there once.
- Recordings at a public https URL, up to 100 MB and 3 hours. Spanish and Japanese recordings need their transcript and can be at most 5 minutes.

## Support

Email info@olewave.com. The server's documentation is at [developers.olewave.com/olign/mcp](https://developers.olewave.com/olign/mcp/), and its source is in this repository.
