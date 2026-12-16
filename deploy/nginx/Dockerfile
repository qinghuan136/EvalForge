FROM node:22-alpine AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
FROM web AS demo-web
RUN VITE_EVALFORGE_DEMO=true npm run build

FROM nginx:1.30.6-alpine AS demo
COPY --from=demo-web /web/dist/ /usr/share/nginx/html/
COPY deploy/demo/nginx.conf /etc/nginx/conf.d/default.conf

FROM web AS production-web
RUN npm run build

FROM nginx:1.30.6-alpine AS production
COPY --from=production-web /web/dist/ /usr/share/nginx/html/
COPY deploy/nginx/default.conf.template /etc/nginx/templates/default.conf.template
