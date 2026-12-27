# StreamWebBot (StreamFlix)

Standalone Telegram bot + **Netflix-style Web App UI** powered by TMDB API and embedded Vegaplay player (`https://vegaplay.im/{imdb_id}`).

## Features
- **PM + Group Movie Search**: Send any movie or TV series name in PM or in a group to get a rich poster card with rating, genres, audio languages, IMDb ID, and an instant **Watch Now** stream link.
- **Multiple Result Switcher**: Quickly switch between matching TMDB results inline.
- **Netflix-Style Web App UI**:
  - Hero billboard with Play Now / More Info / + My List
  - Categorized carousels (Trending, Latest Releases, Bollywood & Hindi Hits, Popular Movies, Action & Thriller, Sci-Fi & Fantasy, TV Series, Top Rated)
  - Live debounced search with All / Movies / TV filters
  - Genre browsing for Movies and TV Series
  - `localStorage` **My List** and **Continue Watching**
  - TV Seasons & Episodes browser
  - Responsive 16:9 embedded Vegaplay player (`https://vegaplay.im/{imdb_id}`)
  - Full **Telegram Mini App SDK** integration (`WebAppInfo` in PM + deep-link in Groups)
- **Force Subscribe**: Supports public & private channels, `ChatJoinRequest` instant verification, and bilingual **Refresh / Try Again** callback (referenced from `ImoviesMagicBot`).
- **MongoDB with In-Memory Fallback**: Tracks users for `/stats` and `/broadcast`, and persists pending join requests.

## Quick Start (Local)
```bash
cd d:\python\Telegrambots\StreamWebBot
pip install -r requirements.txt
python main.py
```

Open `http://localhost:8080` in your browser to preview the Netflix-style Web App.

## HTTPS Domain for Telegram Mini App
Telegram requires `https://` for native `WebAppInfo` buttons inside Telegram. When deploying to Koyeb / Render / Railway / Heroku (or using Cloudflare Tunnel for local testing), update `.env`:
```env
WEB_APP_URL=https://your-domain.koyeb.app
```
