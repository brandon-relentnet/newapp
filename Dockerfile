# --- Frontend build ---
FROM node:20-alpine AS ui-build
WORKDIR /ui
COPY frontend/package.json /ui/package.json
# try ci, fallback to install (works whether or not a lockfile exists)
RUN npm ci --no-audit --no-fund || npm install --no-audit --no-fund
COPY frontend/ /ui/
RUN npm run build

# --- Backend runtime ---
FROM python:3.12-alpine
RUN apk add --no-cache docker-cli git openssh-client bash tzdata curl
RUN pip install --no-cache-dir fastapi "uvicorn[standard]" jinja2 python-multipart

WORKDIR /app
COPY app.py /app/app.py
# bring in built SPA
COPY --from=ui-build /ui/dist /app/static

ENV PYTHONUNBUFFERED=1 TZ=America/Chicago
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
