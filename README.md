# YouTube Curriculum Curator

Pipeline pentru construit un curriculum video pentru lecții de matematică și informatică
pe baza canalelor Pauza de Mate, The Organic Chemistry Tutor și Info la Infinit.

**Output**: un singur fișier `curriculum.json` plug-and-play, cu lecții grupate logic
(un video poate acoperi mai multe topicuri — pipeline-ul detectează asta automat).

---

## Arhitectură

```
topics.json            (input: lecțiile ce trebuie acoperite)
    │
    ▼
01_discover.py         (YouTube Data API v3 → search per canal)
    │
    ▼
candidates.json        (toate videourile găsite, dedup, cu metadata)
    │
    ▼
02_analyze.py          (transcript → Claude scoring → curator algorithm)
    │
    ▼
curriculum.json        (lecții finale optimizate, gata de integrat în UI)
```

Fiecare etapă cache-uiește pe disk. Re-run = (aproape) zero cost.

---

## Setup

### 1. Instalează dependințe

```bash
pip install -r requirements.txt
```

### 2. Obține API keys

**YouTube Data API v3** (gratuit, 10K units/zi):
1. https://console.cloud.google.com/apis/credentials
2. Create project → Enable "YouTube Data API v3"
3. Create credentials → API key → copy

**Anthropic API** (Denis are deja acces via Partner Network):
1. https://console.anthropic.com/settings/keys
2. Create key → copy

### 3. Setează variabile de mediu

```bash
export YOUTUBE_API_KEY="AIza..."
export ANTHROPIC_API_KEY="sk-ant-..."
```

---

## Usage

### Discovery (Phase 1)

```bash
python 01_discover.py
```

Cu opțiuni:
```bash
python 01_discover.py \
    --topics topics.json \
    --output cache/candidates.json \
    --max-per-channel 5         # candidate videos per (topic, query) pair
```

**Output**: `cache/candidates.json` — toate videourile găsite (dedup pe video_id).

**Cost API**: ~100 units / search × ~70 topicuri × ~2 canale × ~2 queries =
~28K units. YouTube free tier = 10K/zi. Run în 3 zile sau cere quota increase
(gratuit, durează 24-48h).

### Analyze (Phase 2)

```bash
python 02_analyze.py
```

Cu opțiuni:
```bash
python 02_analyze.py \
    --candidates cache/candidates.json \
    --topics topics.json \
    --output output/curriculum.json \
    --model claude-sonnet-4-5 \
    --max-videos 10              # pentru test rapid
```

**Output**: `output/curriculum.json` — structura finală, plug-and-play.

**Cost API**:
- Transcripts: GRATIS (youtube-transcript-api)
- Claude scoring: ~$0.04 / video × ~150 videos = **~$6 total**

---

## Schema output (curriculum.json)

```jsonc
{
  "_meta": { "topics_total": 71, "candidates_analyzed": 150, ... },
  "lessons": [
    {
      "id": "lesson_001",
      "video": {
        "url": "https://www.youtube.com/watch?v=...",
        "title": "Integrale - Curs complet",
        "channel": "Pauza de Mate",
        "duration_seconds": 2680,
        "thumbnail_url": "...",
        "view_count": 15234
      },
      "topics_covered": [
        {
          "topic_id": "m12_05",
          "title": "Integrala Definită. Formula Leibniz-Newton",
          "score": 9,
          "evidence": "explicarea formulei Leibniz-Newton la minutul 12"
        },
        {
          "topic_id": "m12_06",
          "title": "Integrarea Funcțiilor Raționale. Aplicații",
          "score": 8,
          "evidence": "metoda fracțiilor simple la minutul 28"
        }
      ],
      "covers_multiple": true,        // ← exact ce voiai
      "summary": "Curs complet care acoperă integrala definită...",
      "confidence": 0.92,
      "average_score": 8.5
    },
    // ... mai multe lecții
  ],
  "weakly_covered": [
    // topicuri unde best score < 7 (există video, dar nu e ideal)
  ],
  "uncovered": [
    // topicuri fără niciun video relevant
  ],
  "stats": { ... }
}
```

---

## Customizare

### Adaugă un canal nou

Editează `topics.json` → `channels`:
```json
"new_channel": {
  "id": "UC...",
  "name": "Nume Canal",
  "language": "ro",
  "subjects": ["mathematics", "informatics"]
}
```

### Adaugă un topic nou

```json
{
  "id": "m12_08",
  "subject": "mathematics",
  "class": 12,
  "title": "Topic Nou",
  "queries_ro": ["query 1", "query 2"],
  "queries_en": ["query in english"]
}
```

Re-rulează `01_discover.py` apoi `02_analyze.py`. Cache-ul existent e preservat,
doar noul topic generează API calls.

### Tune-uiește criteriul curatorului

În `02_analyze.py` → `curate()`, parametrul `min_primary_score` (default 7)
controlează câtă acoperire trebuie ca un video să fie "primary". Scade la 6
pentru mai multă tolerantă.

---

## Ce poți face cu output-ul

`curriculum.json` poate fi consumat direct:
- React/Vite app → `import curriculum from './curriculum.json'`
- Supabase → seed table cu `lessons[]`
- Vizualizări (graf de capitole) → folosește `topics_covered` pentru link-uri logice

Structura e gândită ca **node + edges**: fiecare lesson e un nod, iar
`topics_covered` cu mai multe topicuri = edges între topicuri în graful tău vizual.

---

## Troubleshooting

**"YOUTUBE_API_KEY missing"** → exportă-l înainte de a rula.

**"Quota exceeded"** → ai trecut de 10K units/zi. Așteaptă midnight PT sau cere
quota increase (gratuit) de la Google Cloud Console.

**"NoTranscriptFound" pentru multe videouri** → unele canale nu au transcripts
activate sau auto-generated în RO. Pipeline-ul le marchează cu confidence
scăzută și folosește doar title + description pentru scoring.

**Scoring inconsistent** → încearcă `--model claude-opus-4-7` (mai scump dar
mai precis). Sau adaugă query-uri mai specifice în `topics.json`.
