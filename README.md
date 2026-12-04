# discord-pull

Bot wysyła filmy i obrazki z subredditów, profili użytkowników Reddita i nisz RedGifs na kanały Discorda. Działa za darmo, bez własnego serwera:

- **GitHub Actions** pobiera treści i wysyła je na Discorda,
- **Cloudflare Worker + D1** trzyma stan (`sources`, `posted`, rotation, schedule), odpala cron i obsługuje komendy `/add`, `/remove`, `/list`, `/post`, `/when`.

Stan **nie jest już commitowany** do gita. Actions czyta/zapisuje go przez `GET/PUT /state` na Workerze (sekret `STATE_SECRET`).

Każde uruchomienie obsługuje 5 kolejnych źródeł, a następne bierze kolejne, w pętli. Z subredditów brane są najlepsze posty dnia (`top/?t=day`), od użytkowników posty z ostatnich 24 godzin, z RedGifs filmy z niszy w kolejności `?order=hot`. Gdy nie ma nic nowego, bot wysyła jeden starszy, jeszcze niewysłany post.

**Deduplikacja** (globalna): ID posta / crossposta, znormalizowany URL mediów, ID RedGifs, **SHA-256** bajtów, **dHash** obrazów (≤ `DHASH_MAX_DISTANCE`) oraz filmy: **≥2 z 3 klatek** muszą trafić przy ciaśniejszym `VIDEO_DHASH_MAX_DISTANCE` (samotna podobna klatka nie kasuje unikalnego filmu). Warianty z dużym znakiem wodnym / napisami zwykle **nie** są łączone — bezpieczniej przepuścić niż usunąć inny materiał.

**Historia `posted`:** limit ilościowy `MAX_HISTORY` (domyślnie 20 000), **bez TTL**. Przy przycinaniu najpierw wypadają gołe ID postów; dłużej zostają `url:` / `sha256:` / `dhash:` / `vhash:` / `redgifs:`.

### Jednorazowe czyszczenie kanałów

```powershell
$env:DISCORD_TOKEN = "TOKEN"
# opcjonalnie stan z D1:
$env:STATE_API_URL = "https://discord-pull.…workers.dev"
$env:STATE_SECRET = "…"
python cleanup_channels.py              # dry-run
python cleanup_channels.py --apply      # usuwa
```

## Komendy

| Komenda | Co robi | Kto może |
|---|---|---|
| `/add source:r/nazwa [channel:#kanał]` | Dodaje źródło do D1. | Zarządzanie kanałami |
| `/remove source:…` | Usuwa źródło. | j.w. |
| `/post source:…` | Wysyła od razu (Actions). | j.w. |
| `/list` | Lista źródeł. | wszyscy |
| `/when [channel:#kanał]` | Czas kolejnego posta **dla każdego źródła** na kanale. | wszyscy |

## Instrukcja (hybryda D1 + Actions)

### 1. Repo GitHub + bot Discord

1. Sforkuj / użyj szablonu repozytorium.
2. **Settings → Secrets and variables → Actions** — dodaj:
   - `DISCORD_TOKEN`
   - `STATE_API_URL` — URL Workera, np. `https://discord-pull.TWOJE_KONTO.workers.dev`
   - `STATE_SECRET` — długi losowy sekret (ten sam co w Workerze)
3. Zaproś bota (uprawnienia: wiadomości + załączniki), włącz kanały 18+ jeśli trzeba.
4. **Actions → Register command → Run workflow**.

### 2. Cloudflare Worker + D1

W katalogu `discord-pull`:

```bash
npx wrangler login
npx wrangler d1 create discord-pull
```

Wklej `database_id` do `wrangler.toml`, potem:

```bash
npx wrangler d1 execute discord-pull --remote --file=schema.sql
npx wrangler secret put DISCORD_PUBLIC_KEY
npx wrangler secret put GITHUB_TOKEN
npx wrangler secret put STATE_SECRET
```

W `wrangler.toml` lub dashboardzie ustaw `GITHUB_REPO` = `login/nazwa-repo` (Contents: **Read**, Actions: **Read and write** wystarczy na tokenie).

```bash
npx wrangler deploy
```

Cron jest w `wrangler.toml` (`*/10 * * * *`). Discord → **Interactions Endpoint URL** = adres Workera.

`GITHUB_TOKEN` (fine-grained): Actions read/write; Contents już nie musi mieć write (stan jest w D1).

### 3. Migracja istniejącego stanu z JSON

Jeśli masz już `sources.json` / `posted.json` w repo:

```powershell
$env:STATE_API_URL = "https://discord-pull.…workers.dev"
$env:STATE_SECRET = "…"
python migrate_state_to_d1.py
```

Po udanej migracji pliki JSON w repo są tylko archiwum / fallbackiem lokalnym — bot w Actions korzysta wyłącznie z `/state`.

### 4. Smoke test

1. `/list` — źródła z D1  
2. `/when` — harmonogram (po pierwszym przebiegu feeda)  
3. `/post source:…` — Actions log: `Stan: zdalny D1 przez …/state`

## API `/state`

| Metoda | Auth | Opis |
|---|---|---|
| `GET /state` | `Authorization: Bearer STATE_SECRET` | `{ sources, posted, rotation, schedule, repository }` |
| `PUT /state` | j.w. | Zapis: `posted` / `rotation` / `schedule` albo pełny import (`sources` + …) |

## Ustawienia w `bot.py`

- `SOURCES_PER_RUN` – ile źródeł na przebieg (domyślnie 5)
- `TOP_DAY_LIMIT` – ile postów z TOP dnia sprawdzać
- `ROLE_ID` – rola w poście (pusty = wyłączone)
- `MAX_UPLOAD_BYTES` – limit załącznika
