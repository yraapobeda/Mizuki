"""python gen_codes.py [N] — сгенерить N кодов (по умолчанию 100) в data.json и codes.txt.
Не запускай при работающем боте — используй /gen в чате с ботом."""
import sys

from store import Store

n = int(sys.argv[1]) if len(sys.argv) > 1 else 100
store = Store()
codes = store.gen_codes(n)
with open("codes.txt", "w", encoding="utf-8") as f:
    f.write("\n".join(codes) + "\n")
print(f"готово: {len(codes)} кодов -> codes.txt")
