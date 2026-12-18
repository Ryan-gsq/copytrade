FROM node:22-alpine AS builder

WORKDIR /web

COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY tsconfig.json vite.config.ts index.html ./
COPY public ./public
COPY src ./src

RUN npm run build

FROM caddy:2-alpine

COPY --from=builder /web/dist /srv
