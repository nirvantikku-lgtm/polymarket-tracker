FROM python:3.12-slim
WORKDIR /app
COPY requirements-stream.txt .
RUN pip install --no-cache-dir -r requirements-stream.txt && useradd --create-home --uid 10001 paper && mkdir /data && chown paper:paper /data
COPY main.py paper.py research.py validation.py stream.py operations.py replay.py odds.py study.py lab.py lab_profiles.py arb_lab.py smart_money.py sports_odds.py ./
USER paper
ENV PYTHONUNBUFFERED=1
CMD ["python","main.py","paper","run","--db","/data/paper.sqlite3","--file","/data/paper_log.jsonl","--limit","200","--max-candidates","5","--interval-seconds","60"]
