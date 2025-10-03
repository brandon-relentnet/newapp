# NewApp UI

FastAPI backend + React/Vite frontend to deploy static Vite apps into Nginx containers on a Docker network (e.g., Unraid + Nginx Proxy Manager).

## Build & Run

```bash
docker build -t newapp-ui:latest .
docker rm -f newapp-ui >/dev/null 2>&1 || true
docker run -d \
  --name newapp-ui \
  --restart unless-stopped \
  --network reverse-proxy \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /mnt/user/appdata/sites:/mnt/user/appdata/sites \
  -e TZ="America/Chicago" \
  newapp-ui:latest
