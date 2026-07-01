# NextUp — installation and operation

NextUp consists of two long-running processes plus a reverse proxy:

- **Daemon** (`nextup.service`): polls feeds, scores items via the LLM, runs decay/retention.
- **Web UI** (`nextup-web.service`): uvicorn/FastAPI listening on `127.0.0.1:8090`.
- **Reverse proxy** (e.g. nginx): terminates/forwards TLS and proxies to `127.0.0.1:8090`.

Requirements: Linux with systemd, Python >= 3.10, and an LLM backend (Ollama by default,
or any OpenAI-compatible endpoint).

## Server setup (as root)

```bash
apt-get update && apt-get install -y nginx git python3-venv
id nextup || useradd --system --home /opt/nextup --shell /usr/sbin/nologin nextup
install -d -o nextup -g nextup /opt/nextup /var/lib/nextup /var/log/nextup

# Fetch the code
git clone <repo> /opt/nextup
cd /opt/nextup
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

# Configuration
cp config.yaml.example config.yaml
# Generate and fill in the secrets:
./venv/bin/python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"   # security.fernet_key
./venv/bin/python -c "import secrets;print(secrets.token_urlsafe(48))"                                  # security.session_secret
# Point llm.base_url/model at your own LLM backend.
chmod 600 config.yaml && chown nextup:nextup config.yaml
chown -R nextup:nextup /opt/nextup

# Services
cp deploy/nextup.service deploy/nextup-web.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now nextup-web.service nextup.service

# nginx reverse proxy
cp deploy/nginx-nextup.conf /etc/nginx/sites-available/nextup.conf
ln -sf /etc/nginx/sites-available/nextup.conf /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx

# Create the first user (password is prompted interactively)
sudo -u nextup ./venv/bin/python -m scripts.create_user --login <login>
```

## Running without systemd (for development)

```bash
cd /opt/nextup
./venv/bin/python run_daemon.py --config config.yaml
./venv/bin/python run_web.py --config config.yaml
```

## TLS / reverse proxy

NextUp aggregates sensitive content (mail/chat/tickets/calendar) and credentials for
several backends. Do not expose it directly; always place it behind a reverse proxy
that terminates TLS. The bundled `deploy/nginx-nextup.conf` is one example — any
TLS-terminating reverse proxy (nginx, Caddy, Traefik, etc.) works, as long as it
forwards to `127.0.0.1:8090` and passes the original `Host` header. Restrict access to
trusted networks/users as appropriate for your environment.

## Updates

```bash
cd /opt/nextup && git pull
./venv/bin/pip install -r requirements.txt
systemctl restart nextup.service nextup-web.service
```
