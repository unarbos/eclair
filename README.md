# Eclair — Image-to-Video Generation Subnet

**Bittensor Subnet 66**

Miners run image-to-video (I2V) generators. Validators sample real video clips, extract the first frame, generate a description via GPT-4o, and challenge miners to produce video from the frame + prompt. Scoring uses GPT-4o forced-choice comparison: which video looks more real? Winner takes all.

```
┌─────────────────────────────────────────────────────────────────────────┐
│                      SAMPLE GENERATION LOOP                             │
├─────────────────────────────────────────────────────────────────────────┤
│  1. Download random video from Hippius "lot-of-videos" bucket           │
│  2. Extract 5s clip and first frame                                     │
│  3. Generate prompt via GPT-4o description                              │
│  4. Query each miner's I2V chute                                        │
│  5. Score each miner vs original using GPT-4o forced choice             │
│  6. Upload sample to "eclair-samples" bucket with full metadata         │
└─────────────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────────────┐
│                        WEIGHT SETTING LOOP                              │
├─────────────────────────────────────────────────────────────────────────┤
│  1. Read accumulated scores (win rates per miner)                       │
│  2. King-of-the-hill: challenger must beat king by 5% epsilon           │
│  3. Winner-take-all: king gets 1.0, everyone else 0.0                   │
│  4. Set weights on chain every 30 blocks                                │
└─────────────────────────────────────────────────────────────────────────┘
```

## Quick Start

```bash
# 1. Clone
git clone https://github.com/unarbos/eclair.git
cd eclair

# 2. Configure
cp env.example .env
# Edit .env with your API keys and wallet info

# 3. Run with Docker
docker compose up -d

# Or run directly (requires Python 3.12+, ffmpeg)
pip install -e .
eclair
```

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `CHUTES_API_KEY` | Yes | Chutes API key for I2V generation |
| `OPENAI_API_KEY` | Yes | OpenAI API key for GPT-4o evaluation |
| `HIPPIUS_SEED_PHRASE` | Yes | Hippius subaccount seed phrase |
| `WALLET_NAME` | No | Bittensor wallet name (default: `default`) |
| `HOTKEY_NAME` | No | Hotkey name (default: `default`) |
| `NETWORK` | No | Bittensor network (default: `finney`) |
| `NETUID` | No | Subnet UID (default: `66`) |

## Mining

Miners deploy an I2V chute on [Chutes.ai](https://chutes.ai) and commit the slug on-chain.

### Your Chute Must Accept

```json
{
  "prompt": "A person walks through a park...",
  "image": "<base64 encoded first frame>",
  "fps": 16,
  "frames": 81,
  "resolution": "480p",
  "fast": true
}
```

Your chute should return the generated video as `video/mp4`.

### Commit Your Chute

```bash
python miner.py \
  --chute-slug your-chute-slug \
  --wallet-name my_wallet \
  --hotkey-name my_hotkey \
  --network finney \
  --netuid 66
```

⚠️ **ONE COMMITMENT PER HOTKEY, PERMANENTLY.** Cannot update or re-commit. To change chutes, register a new hotkey.

### Commitment Format

```json
{"generator_chute": "your-chute-slug"}
```

## Scoring

- **Metric:** GPT-4o forced choice — which video (original vs generated) looks more real?
- **Win:** Generated video chosen as more real than the original clip
- **Score:** Win rate = wins / total samples
- **Weights:** King-of-the-hill winner-take-all
  - Earliest committed miner is default king
  - Challenger must beat king's win rate by 5% (epsilon) to dethrone
  - King gets 1.0, everyone else 0.0

## Storage

All evaluation samples are stored in Hippius S3 for reproducibility:

```
s3://eclair-samples/
 └── 2026-03-30_12-34-56/
     ├── original_clip.mp4
     ├── first_frame.png
     ├── miner_5FHneW46.mp4
     ├── miner_8Abc1234.mp4
     └── metadata.json
```

Each `metadata.json` contains:
- Source video info (bucket, key, clip timing)
- GPT-4o generated prompt
- Per-miner evaluation results (wins, confidence, reasoning, artifacts)
- All hotkeys and chute slugs

## Validating

### Requirements
- Bittensor wallet registered as validator on subnet 66
- Python 3.12+, ffmpeg

### Run

```bash
git clone https://github.com/unarbos/eclair.git
cd eclair
pip install -e .
eclair
```

### With PM2

```bash
pm2 start bash --name eclair-validator -- scripts/run_validator.sh
pm2 start bash --name eclair-api -- scripts/run_api.sh
pm2 start bash --name eclair-autoupdate -- scripts/auto_update.sh
pm2 save
```

### With Docker

```bash
docker compose up -d
```

## API

Dashboard backend runs on port 3710:

| Endpoint | Description |
|----------|-------------|
| `GET /` | API overview |
| `GET /api/metagraph` | Full subnet metagraph |
| `GET /api/commitments` | Miner chute commitments |
| `GET /api/scores` | Current win rates and sample counts |
| `GET /api/price` | Token price, emission data |
| `GET /api/history` | Score history over time |
| `GET /api/eval-progress` | Live evaluation progress |
| `GET /api/health` | Service health check |

## Project Structure

```
├── eclair.py              # Main validator (sample + weight loops)
├── miner.py               # One-shot chute commitment script
├── eval/
│   ├── video.py           # Video processing (ffmpeg wrappers)
│   └── scoring.py         # Winner-take-all weight computation
├── api/
│   └── server.py          # FastAPI dashboard backend
├── scripts/
│   ├── auto_update.sh     # Git auto-update loop
│   ├── run_validator.sh   # PM2 wrapper for validator
│   └── run_api.sh         # PM2 wrapper for API
├── state/                 # Runtime state (scores, history)
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
└── env.example
```

## License

MIT
