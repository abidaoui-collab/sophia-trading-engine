FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt websockets==15.0.1 \
 && groupadd -g 10001 sophia && useradd --uid 10001 --gid sophia --no-create-home sophia \
 && install -d -o sophia -g sophia -m 0700 /data
COPY app/ app/
COPY windows/desk.py windows/market.py windows/
USER 10001:10001
CMD ["python", "-m", "uvicorn", "windows.desk:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-proxy-headers", "--no-access-log"]
