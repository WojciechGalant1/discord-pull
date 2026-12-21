# discord-pull

Bot Discorda, który cyklicznie wrzuca **filmy i obrazki** z subredditów, profili użytkowników Reddita oraz **nisz RedGifs** (kategorii / tagów na [redgifs.com](https://www.redgifs.com)) na wybrane kanały.

Działa **bez własnego VPS**: Cloudflare Worker (cron + komendy) uruchamia GitHub Actions, a Actions pobierają media i wysyłają je na Discorda. Stan (źródła, historia wysłanych treści) trzyma **Cloudflare D1** przez endpoint `/state` — **nie jest commitowany** do gita przy każdym przebiegu.

> **Treści dla dorosłych.** Kanały docelowe ustaw jako **kanały z ograniczeniem wiekowym** (NSFW). Bot nie weryfikuje wieku użytkowników — to Twoja odpowiedzialność jako administratora serwera.

## Spis treści

- [Wymagania wstępne](#wymagania-wstępne)
- [Jak to działa](#jak-to-działa)
- [Limity minut GitHub Actions](#limity-minut-github-actions)
- [Instalacja](#instalacja)
- [Komendy](#komendy)
- [Ustawienia w `config.py`](#ustawienia-w-configpy)
- [API `/state`](#api-state)
- [Deduplikacja](#deduplikacja)
- [Narzędzia](#narzędzia)
- [Aktualizacja z szablonu](#aktualizacja-z-szablonu)
- [Rozwiązywanie problemów](#rozwiązywanie-problemów)
- [Licencja i uwagi prawne](#licencja-i-uwagi-prawne)

## Wymagania wstępne

- konto [GitHub](https://github.com)
- serwer Discord, na którym masz uprawnienia **administratora** (albo co najmniej zarządzanie kanałami / integracjami)
- konto [Cloudflare](https://dash.cloudflare.com) (darmowy plan wystarczy)

Wszystko da się uruchomić na **darmowych** limitach (z zastrzeżeniami poniżej):

| Usługa | Darmowy plan — na co uważać |
|---|---|
| **GitHub Actions** | Public: minuty bez limitu. **Private: 2000 min/mies.** — patrz [tabela](#limity-minut-github-actions). |
| **Cloudflare Workers** | m.in. ok. **100 000 żądań dziennie**; **cron też się liczy** do limitu. |
| **Cloudflare D1** | darmowy tier wystarczy na stan bota. |

## Jak to działa

```mermaid
flowchart LR
  cron[Cloudflare_cron] --> worker[Worker]
  discord[Discord_slash] --> worker
  worker -->|"workflow_dispatch"| actions[GitHub_Actions]
  actions -->|"pobierz media"| sources[Reddit_ArcticShift_RedGifs]
  actions -->|"wyślij załączniki"| channel[Kanal_Discord]
  worker <-->|"GET_PUT_/state"| d1[Cloudflare_D1]
  actions <-->|"STATE_SECRET"| worker
```

1. **Worker** co N minut (cron) albo po `/post` odpala workflow Actions i obsługuje komendy `/add`, `/remove`, `/list`, `/when`.
2. **Actions** uruchamiają `bot.py`: pobierają treści, deduplikują, wysyłają pliki na kanał.
3. **D1** (przez `GET`/`PUT /state`) trzyma listę źródeł, historię `posted`, rotation i schedule.

Jedno uruchomienie obsługuje domyślnie **5 kolejnych źródeł** z kolejki (`SOURCES_PER_RUN`). Z subredditów brane są najlepsze posty dnia, od użytkowników — z ostatnich 24 h, z RedGifs — z niszy (`order=hot`). Gdy nie ma nic nowego, bot próbuje starszy, jeszcze niewysłany materiał.

**Zależność od Arctic Shift:** Reddit blokuje IP GitHub Actions, więc posty z Reddita idą przez publiczne archiwum [Arctic Shift](https://github.com/ArthurHeitmann/arctic_shift) (API Photon). Konta Reddita nie potrzebujesz. Nowe posty trafiają do archiwum z opóźnieniem (minuty–ok. godziny). Jeśli archiwum padnie albo ograniczy dostęp, **ścieżka Reddit przestaje działać**; RedGifs działa osobno.

## Limity minut GitHub Actions

Przy **prywatnym** repozytorium masz **2000 darmowych minut / miesiąc**. Jedno uruchomienie trwa zwykle **ok. 1–3 minuty**.

| Cron | Uruchomień / mies. (≈30 dni) | Minuty przy 1–3 min/run | Mieści się w 2000 min? |
|---|---:|---:|---|
| co **10** min (`*/10 * * * *`) | ≈ 4320 | ≈ **4300–13 000** | **Nie** |
| co **30** min | ≈ 1440 | ≈ **1440–4300** | Raczej **nie** (przy ≥2 min/run) |
| co **60** min (`0 * * * *`) | ≈ 720 | ≈ **720–2160** | Na granicy — OK przy krótkich runach |
| co **2 h** (`0 */2 * * *`) | ≈ 360 | ≈ **360–1080** | **Tak** (bezpieczniej) |

**Rekomendacja crona**

| Widoczność repo | Proponowany cron w `wrangler.toml` |
|---|---|
| **Public** | `*/10 * * * *` (co 10 minut) |
| **Private** | `0 * * * *` (co godzinę) albo rzadziej, np. `0 */2 * * *` |

## Instalacja

### 1. Utwórz repozytorium na GitHubie

1. Otwórz to repozytorium → **Use this template → Create a new repository** (to **nie** jest fork — patrz [Aktualizacja z szablonu](#aktualizacja-z-szablonu)).
2. Wybierz widoczność:
   - **Private** — kod i sekrety bezpieczniejsze; pamiętaj o limicie **2000 min** Actions (cron co godzinę lub rzadziej).
   - **Public** — minuty Actions bez limitu. **Tokeny w Secrets zostają ukryte**, ale każdy widzi kod. Przy treściach dla dorosłych: nie trzymaj w repo wrażliwej historii — stan jest w D1, ale stare pliki `posted.json` / `sources.json` w historii gita mogą nadal ujawniać ID kanałów i to, co bot kiedyś wysłał.
3. **Settings → Actions → General**:
   - **Actions permissions:** Allow all actions and reusable workflows,
   - **Workflow permissions:** Read and write permissions → **Save**.
4. **Settings → Secrets and variables → Actions** — dodaj sekrety (Worker możesz postawić najpierw, potem wróć tu z URL):
   - `DISCORD_TOKEN` — token bota (**jak hasło**: nigdy nie wklejaj go do `bot.py` i nie commituj),
   - `STATE_API_URL` — np. `https://discord-pull.TWOJE_KONTO.workers.dev`,
   - `STATE_SECRET` — długi losowy string (**ten sam** co sekret Workera).

**Szablon a stan:** „Use this template” **kopiuje pliki**, w tym ewentualne `sources.json` / `posted.json`. Przy konfiguracji z D1 bot i tak startuje ze **świeżej bazy** (puste źródła, aż dodasz je `/add` albo zaimportujesz migracją). Lokalne JSON z szablonu mogą wskazywać na cudze `repository` — wtedy przy fallbacku plikowym bot je **ignoruje**. Nie polegaj na skopiowanej historii z oryginału; dodaj własne źródła.

### 2. Utwórz bota Discorda

1. [Discord Developer Portal](https://discord.com/developers/applications) → **New Application**.
2. Zakładka **Bot** → **Reset Token** → skopiuj token → wklej jako sekret `DISCORD_TOKEN` na GitHubie.
3. Skopiuj **Application ID** (General Information) i otwórz (podmień `APPLICATION_ID`):

   `https://discord.com/oauth2/authorize?client_id=APPLICATION_ID&scope=bot+applications.commands&permissions=52224`

   Bitmaska **52224** to uprawnienia:
   - View Channel
   - Send Messages
   - Embed Links
   - Attach Files
4. Wybierz serwer i zatwierdź.
5. Na kanałach z treściami 18+ włącz **Kanał z ograniczeniem wiekowym**.
6. (Opcjonalnie) oznaczanie roli w postach: ustaw `ROLE_ID` w [`config.py`](#ustawienia-w-configpy). ID roli: włącz **Tryb dewelopera** w Discordzie → PPM na roli → **Kopiuj ID**. Przy roli włącz wzmianki albo daj botowi uprawnienie do wzmiankowania ról.

### 3. Token GitHuba dla Workera

Worker potrzebuje PAT, żeby odpalać Actions (`workflow_dispatch`).

1. GitHub → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. Ustaw **Expiration**. Po wygaśnięciu cron i `/post` przestaną startować — wtedy wygeneruj nowy token i podmień go w Cloudflare: Worker → **Settings → Variables and Secrets** → sekret `GITHUB_TOKEN` (albo `npx wrangler secret put GITHUB_TOKEN`).
3. **Repository access:** tylko Twoje repozytorium discord-pull.
4. Uprawnienia repo: **Actions** Read and write, **Contents** Read (zapis stanu jest w D1).
5. Skopiuj `github_pat_…`.

### 4. Cloudflare Worker + D1

W katalogu projektu:

```bash
npx wrangler login
npx wrangler d1 create discord-pull
```

Wklej otrzymane `database_id` do [`wrangler.toml`](wrangler.toml), potem:

```bash
npx wrangler d1 execute discord-pull --remote --file=schema.sql
npx wrangler secret put DISCORD_PUBLIC_KEY   # Public Key z General Information (NIE token bota)
npx wrangler secret put GITHUB_TOKEN
npx wrangler secret put STATE_SECRET          # ten sam co sekret Actions
```

W `wrangler.toml` lub w dashboardzie (po **Deploy**, nie w samym edytorze kodu):

- **Settings → Variables and Secrets** → zmienna `GITHUB_REPO` = `login/nazwa-repo`
- ustaw cron zgodnie z [tabelą](#limity-minut-github-actions) (`[triggers] crons` w `wrangler.toml`)

```bash
npx wrangler deploy
```

Skopiuj URL Workera (`https://….workers.dev`):

1. Wklej go jako `STATE_API_URL` w sekretach Actions (jeśli jeszcze nie).
2. Discord Developer Portal → **General Information** → **Interactions Endpoint URL** = ten sam URL → Save. Discord od razu weryfikuje podpis (`DISCORD_PUBLIC_KEY`).

Następnie na GitHubie: **Actions → Register command → Run workflow**. Po chwili komendy widać na serwerze (czasem Ctrl+R w Discordzie).

Ścieżka w panelu Cloudflare: po pierwszym deployu wyjdź z **Edit code** / Quick Edit do strony Workera → **Settings** (Variables, Triggers). Dla początkujących: cron i sekrety ustawia się w **Settings**, nie w samym pliku wklejonym w Quick Edit — przy `wrangler deploy` źródłem prawdy jest repo + `wrangler.toml`.

### 5. Migracja starego stanu z JSON (opcjonalnie)

Jeśli masz już lokalne `sources.json` / `posted.json` / `rotation.json` / `schedule.json`:

```powershell
# Windows PowerShell — albo trzymaj wartości w .dev.vars (gitignored)
python migrate_state_to_d1.py
```

```bash
# Linux / macOS
export STATE_API_URL="https://discord-pull.…workers.dev"
export STATE_SECRET="…"
python migrate_state_to_d1.py
```

Po migracji bot w Actions korzysta wyłącznie z `/state`.

### 6. Smoke test

1. `/add source:r/NazwaSubreddita` na kanale docelowym  
2. `/list` — źródła z D1  
3. `/post source:r/NazwaSubreddita` — w logu Actions: `Stan: zdalny D1 przez …/state`  
4. `/when` — czasy po pierwszym przebiegu kolejki  

## Komendy

Odpowiedzi są ephemeral (widzi je tylko osoba, która wpisała komendę). Uprawnienia do komend zmienisz w **Ustawieniach serwera → Integracje → bot**.

| Komenda | Co robi | Kto może |
|---|---|---|
| `/add source:… [channel:#kanał]` | Dodaje źródło (`r/…`, `u/…`, `redgifs/nisza`, `redgifs/tag:nazwa`, `redgifs/user:nazwa` lub link) do D1. Bez `channel` — bieżący kanał. | Zarządzanie kanałami |
| `/remove source:…` | Usuwa źródło (z podpowiedziami). | Zarządzanie kanałami |
| `/post source:…` | Od razu odpala Actions dla jednego źródła (omija kolejkę). | Zarządzanie kanałami |
| `/reddit [enabled:True\|False]` | Tymczasowo wstrzymuje lub wznawia wszystkie źródła z Reddita (`r/…`, `u/…`). Bez parametru — sprawdza status. | Zarządzanie kanałami |
| `/list` | Lista źródeł i kanałów. | Wszyscy |
| `/when [channel:#kanał]` | Szacowany czas **dla każdego źródła** na kanale. | Wszyscy |

## Ustawienia w `config.py`

| Stała | Znaczenie |
|---|---|
| `SOURCES_PER_RUN` | Ile źródeł w jednym przebiegu (domyślnie 5). Więcej = dłuższy run i więcej minut Actions. |
| `TOP_DAY_LIMIT` | Ile najlepszych postów z dnia sprawdzać. |
| `ROLE_ID` | ID roli wzmiankowanej w poście; pusty string = wyłączone. Jak skopiować ID — [krok 2](#2-utwórz-bota-discorda). |
| `MAX_UPLOAD_BYTES` | Limit rozmiaru załącznika. |
| `DHASH_MAX_DISTANCE` / `VIDEO_*` | Progi deduplikacji obrazów i filmów. |

Kolejność kolejki = kolejność dodawania źródeł (`/add`).

## API `/state`

Autoryzacja: nagłówek `Authorization: Bearer STATE_SECRET`.

| Metoda | Opis |
|---|---|
| `GET /state` | `{ sources, posted, rotation, schedule, repository, version }` |
| `PUT /state` | Zapis bota: merge `posted` (suma zbiorów) + `expected_version` (OCC). Konflikt → **409** + aktualny `state`. Pełny import: pole `sources` / `repository`. |

## Deduplikacja

Bot unika ponownego wysłania tego samego materiału (także gdy kilka źródeł trafia na jeden kanał), porównując:

- **ID posta / crossposta** Reddita  
- **znormalizowany URL mediów** (np. `preview.redd.it` ≡ `i.redd.it`)  
- **ID RedGifs** (`redgifs:…`)  
- **SHA-256** bajtów pliku (dokładna kopia)  
- **dHash** obrazów (podobny kadr po ponownym wgraniu / innej kompresji; próg Hamminga `DHASH_MAX_DISTANCE`)  
- **filmy:** co najmniej **2 z 3** klatek (ffmpeg) muszą trafić przy ciaśniejszym `VIDEO_DHASH_MAX_DISTANCE` — jedna podobna klatka nie wystarczy  

Warianty z dużym znakiem wodnym albo napisami zwykle **nie** są łączone (bezpieczniej przepuścić niż usunąć inny materiał).

**Historia `posted`:** limit ilościowy `MAX_HISTORY` (domyślnie 40 000), **bez TTL**. Przy przycinaniu najpierw wypadają gołe ID postów; dłużej zostają klucze `url:` / `sha256:` / `dhash:` / `vhash:` / `redgifs:`.

### Trwały indeks D1 (`DEDUP_BACKEND`)

Obok JSON `meta.posted` jest indeks tabel (`media`, `exact_fingerprints`, `operations`, …) z atomowym **claim**, **lease per kanał**, stanami `publishing` / `uncertain` i API `/v1/fp/*`.

| `DEDUP_BACKEND` | Zachowanie |
|---|---|
| `json` (domyślnie) | Lokalna historia / `meta.posted` |
| `d1` | Claim/exact + channel lease + indeks perceptual z D1 blokują publikację |

W `.dev.vars` (lokalnie, gitignored):

```
DEDUP_BACKEND=d1
STATE_API_URL=https://…
STATE_SECRET=…
DISCORD_TOKEN=…   # opcjonalnie; cleanup czyta też ../dcInfo/main.py
```

```powershell
# 1) Zastosuj schemat (tabele dedup)
npx wrangler d1 execute discord-pull --remote --file=schema.sql
npx wrangler deploy

# 2) Migracja exact keys z JSON (+ DEDUP_BACKEND z .dev.vars)
python migrate_posted_to_fp.py

# 3) Seed z Discorda do D1 (publications + exact + perceptual + vhash_frame + reconcile op:<nonce>)
python cleanup_channels.py --seed-posted --dups-only
# Głębsza historia na raty (zapisuje kursor w D1 seed_cursors):
python cleanup_channels.py --seed-posted --backfill --dups-only --max 400
# Szybki przebieg przyrostowy (tylko nowe posty od ostatniej publikacji w D1):
python cleanup_channels.py --seed-posted --incremental --dups-only
# Bezpieczne usuwanie wyłącznie duplikatów 1:1 (zero ryzyka dla unikalnych treści):
python cleanup_channels.py --apply --exact-only --seed-posted
# Raport CSV par podobnych z linkami do wiadomości Discorda:
python cleanup_channels.py --audit --audit-out audit_pairs.csv
```

Nie musisz ustawiać `$env:DEDUP_BACKEND` w PowerShell, jeśli jest w `.dev.vars`.  
Actions: repo **Variables** → `DEDUP_BACKEND` = `d1`.

## Narzędzia

### `cleanup_channels.py`

Jednorazowe skanowanie kanałów pod kątem powtórek plików i martwych linków Reddit/RedGifs.

```powershell
# Windows PowerShell
$env:DISCORD_TOKEN = "TOKEN"
# opcjonalnie D1:
# $env:STATE_API_URL = "https://…"
# $env:STATE_SECRET = "…"
python cleanup_channels.py           # raport (dry-run)
python cleanup_channels.py --apply   # usuwa
python cleanup_channels.py --audit   # CSV par (gitignore: audit_*.csv)
```

```bash
# Linux / macOS
export DISCORD_TOKEN="TOKEN"
# export STATE_API_URL="https://…"
# export STATE_SECRET="…"
python cleanup_channels.py
python cleanup_channels.py --apply
```

Albo na GitHubie: **Actions → Cleanup duplicate / dead posts** (input `apply` = `apply`, żeby kasować).

### `migrate_state_to_d1.py` / `migrate_posted_to_fp.py`

Import lokalnych JSON do D1 przez `/state` (patrz [krok 5 instalacji](#5-migracja-starego-stanu-z-json-opcjonalnie)). Czyta też lokalne `.dev.vars`, jeśli istnieje. `migrate_posted_to_fp.py` przenosi klucze exact do tabel fingerprintów.

## Aktualizacja z szablonu

**Use this template** tworzy niezależne repozytorium **bez** powiązania fork — nie dostaniesz automatycznych PR-ów z upstreamu.

Żeby ręcznie wciągnąć zmiany z oryginału:

```bash
git remote add upstream https://github.com/WojciechGalant1/discord-pull.git
git fetch upstream
git merge upstream/main
# albo: git rebase upstream/main
```

Rozwiązuj konflikty ostrożnie w `wrangler.toml` (Twoje `database_id`), sekretach i własnej konfiguracji. Po merge zrób `npx wrangler deploy`, jeśli zmienił się Worker.

## Rozwiązywanie problemów

| Objaw | Co sprawdzić |
|---|---|
| Komendy się nie pojawiają | Uruchom workflow **Register command**; odczekaj / Ctrl+R w Discordzie; bot musi mieć scope `applications.commands`. |
| Discord odrzuca **Interactions Endpoint URL** | Zły lub stary `DISCORD_PUBLIC_KEY` (to **Public Key**, nie token bota); Worker musi odpowiadać na POST z weryfikacją podpisu; URL bez zbędnej ścieżki (root Workera). |
| Bot nie pisze na kanł | Uprawnienia kanału (View + Send + Attach); kanał NSFW włączony, jeśli treści 18+; w logu Actions komunikat o 403/50001. |
| Brak postów z Reddita / stare treści | [Arctic Shift](https://github.com/ArthurHeitmann/arctic_shift) ma opóźnienie albo awarię; sprawdź log **Run script** w Actions. |
| Cron / `/post` nie startuje | Wygasł `GITHUB_TOKEN` Workera → nowy PAT i **Settings → Variables and Secrets → GITHUB_TOKEN**; sprawdź `GITHUB_REPO`. |
| `Stan: lokalne pliki JSON` w Actions | Brak sekretów `STATE_API_URL` / `STATE_SECRET` albo Worker nie działa. |
| Limit minut Actions | Repo private + zbyt częsty cron — patrz [tabela](#limity-minut-github-actions). |
| Duplikaty obrazów / filmów | Dedup łapie reupload i podobne kadry; warianty z watermarkiem/napisami mogą przejść celowo. |

## Licencja i uwagi prawne

- Kod: licencja [MIT](LICENSE).
- **Treści** pobierane z Reddita / RedGifs podlegają regulaminom tych serwisów oraz prawom autorskim właścicieli materiałów. Ten bot **nie** udziela licencji na treści — używasz go na własną odpowiedzialność.
- Przestrzegaj [Reddit User Agreement](https://www.redditinc.com/policies/user-agreement) / zasad API oraz regulaminu RedGifs.
- Na serwerze Discord wymagaj kanałów z **ograniczeniem wiekowym** wszędzie tam, gdzie lecą treści 18+.

---

Podgląd działania (opcjonalnie dodaj własne zrzuty do `docs/`): po `/post` na kanale pojawia się załącznik bez tytułu posta; `/when` wypisuje osobny czas dla każdego źródła na kanale.
