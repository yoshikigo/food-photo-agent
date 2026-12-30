# food-photo-agent

**A local vision model estimates calories from a meal photo, Claude reviews the estimate, and each correction makes the next local estimate better informed.**

The meal log is the use case. The part worth reading is the loop: how to use a stronger model as a reviewer, feed its corrections back to a cheaper one, and cut review calls once the cheaper one is good enough.

## AI workflow

```mermaid
flowchart TD
    P["Meal photo"]:::person --> L1["Local vision model, pass 1<br/>estimates items<br/>and calories"]:::local
    MEM[("Memory<br/>lessons + corrected items")]:::code -- "lessons" --> L1
    L1 --> Q{"Item seen before?"}:::code
    MEM -- "corrected items" --> Q
    Q -- "yes" --> L2["Local model, pass 2<br/>text only, adjusts to<br/>the corrected values"]:::local
    Q -- "no" --> G{"Review needed?"}:::code
    L2 --> G
    G -- "still learning,<br/>low confidence,<br/>or random 20% check" --> C["Claude reviews<br/>photo and estimate"]:::claude
    G -- "graduated" --> DB[("Postgres<br/>local and final values")]:::code
    C -- "corrected values" --> DB
    C --> MEM
    DB -- "median error of<br/>last 20 reviews" --> G
    DB --> R["Reply and daily progress"]:::person

    classDef local fill:#d9f2e3,stroke:#1a7f4b,color:#0b2e1c
    classDef claude fill:#fde3d3,stroke:#c4562a,color:#4a1d0a
    classDef person fill:#dbe9ff,stroke:#2f6fdb,color:#0c2450
    classDef code fill:#eceff3,stroke:#6b7685,color:#1c232c
```

Green = local model · orange = Claude · blue = person · grey = code or data

1. The local model estimates items, portions and macros. Its prompt includes lessons from earlier reviews.
2. If an item matches a corrected one, the local model gets a second, text-only pass with those reference values.
3. Claude sees the photo and the local estimate, then returns corrected items and up to three general lessons as structured output.
4. Both the local and the final values are stored, so the error can be measured per meal.
5. When the median calorie error over the last 20 reviews is 15% or less, the local model "graduates". After that only about 20% of photos, plus low-confidence ones, go to review.

This is memory in the prompt, not fine-tuning. No weights change.

## Design choices

| Choice | Why |
|---|---|
| Error is measured against Claude, not a food scale | It shows whether the local model agrees with the reviewer, **not** whether either is right |
| A failed review keeps the local values and is marked `failed` | Logging never blocks on an API; `review-pending` catches up later |
| A database trigger rejects inserts that have no photo hash | A chat agent did skip the script and write its own guesses. A prompt rule was not enough, so the database enforces it |
| The rejection message tells the agent which command to run | The agent can recover without a person |
| Langfuse traces hold tokens, cost and local-vs-final calories, never the image | Observability without storing photos in a second place |

## Quick start

Needs Python 3.10+, PostgreSQL 14+, and Ollama with a vision model.

```bash
pip install -r requirements.txt
createdb meals
for f in sql/*.sql; do psql -d meals -v ON_ERROR_STOP=1 --single-transaction -f "$f"; done

cat > .env <<'ENV'
FOOD_DSN=postgresql://meals:change-me@127.0.0.1:5432/meals
FOOD_PHOTO_MODEL=qwen3-vl:8b
FOOD_REVIEW_API_KEY=
ENV

python3 food_photo.py estimate lunch.jpg --dry-run -v    # local only, writes nothing
python3 food_photo.py estimate lunch.jpg
python3 food_photo.py today
python3 food_photo.py learning
```

Without an API key it runs local-only and marks each meal for later review. The daily targets in `sql/002_learning.sql` are placeholders; set your own with `food_photo.py targets`.

- **As an agent skill:** `skill/SKILL.md` tells a chat agent when to call the script and to relay its output unchanged.
- **Dashboard:** import `grafana/calorie-tracker.json` in Grafana and pick your PostgreSQL data source.

## Does the memory help?

`evals/run_eval.py` re-runs the local model on photos that were already reviewed, with and without the lessons and reference values, and compares the calorie error per photo.

```mermaid
flowchart LR
    S[("Reviewed photos<br/>+ final values")]:::code --> A["Local model<br/>no memory"]:::local
    S --> B["Local model<br/>with memory"]:::local
    M["Memory rebuilt from<br/>earlier meals only"]:::code --> B
    A --> D["Compare calorie error<br/>photo by photo"]:::code
    B --> D
    D --> V["Keep it, drop it,<br/>or no clear difference"]:::person

    classDef local fill:#d9f2e3,stroke:#1a7f4b,color:#0b2e1c
    classDef claude fill:#fde3d3,stroke:#c4562a,color:#4a1d0a
    classDef person fill:#dbe9ff,stroke:#2f6fdb,color:#0c2450
    classDef code fill:#eceff3,stroke:#6b7685,color:#1c232c
```

```bash
python3 evals/run_eval.py                                  # last 20 photos: no memory vs. full memory
python3 evals/run_eval.py --variants none,lessons,refs,both --runs 3
python3 evals/run_eval.py --truth evals/truth.csv          # use weighed meals (id,kcal) where you have them
```

- **No peeking:** each photo only gets lessons and references learned before that meal. References are rebuilt in a temporary table and the database session is read-only.
- **Local only:** it calls Ollama, never Claude.
- **A verdict, not just a score:** paired differences with a 95% bootstrap interval. Under 10 photos it refuses to conclude anything.
- **Limit:** without `--truth`, the answer key is Claude's review. Claude saw the local estimate while reviewing, so the key can lean towards it.

Results go to `evals/results/`, which git ignores because they describe your meals.

## Privacy

During review the photo is sent to the Anthropic API. Use `--review off` for one photo or `FOOD_REVIEW_MODE=off` for all of them. Photos are also kept in `FOOD_PHOTO_DIR` so they can be reviewed again.

## Tests

```bash
TEST_DSN=postgresql://meals:pw@127.0.0.1:5432/meals_test python3 tests/selftest.py
```

50 end-to-end checks against a real Postgres, with fake Ollama, Claude and Langfuse servers. Use an empty test database, because the test deletes data. The checks cover the workflow; accuracy is measured by the eval above, which has its own 17 checks:

```bash
TEST_DSN=postgresql://meals:pw@127.0.0.1:5432/meals_test python3 tests/test_eval.py
```

## 中文說明

拍一張餐點照片，本機模型先估熱量，Claude 再審查。Claude 的修正會存成「經驗」和「參考值」，本機模型下次估的時候會帶上。最近 20 筆的誤差中位數降到 15% 以下，就只抽查約 20%，省 API 費用。

- 誤差是跟 Claude 比，不是跟實際秤重比。照片估算只適合看趨勢，不是醫療或營養建議。
- `evals/run_eval.py` 用審查過的照片重考地端模型，比較「帶經驗」和「不帶」哪個準，用來決定這套記憶值不值得留。
- 所有指令和環境變數寫在 `food_photo.py` 開頭。
- 介面、prompt 和回覆是繁體中文。

## License

Apache-2.0
