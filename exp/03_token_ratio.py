import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.llm.client import LLMClient

client = LLMClient(Settings())
for n in (500, 5000, 50000):
    prompt = "西湖" * n
    tokens = client.chat([{"role": "user", "content": prompt}], max_tokens=8).prompt_tokens
    print(f"len(prompt)={len(prompt)}  prompt_tokens={tokens}  ratio={len(prompt) / tokens:.2f}")
