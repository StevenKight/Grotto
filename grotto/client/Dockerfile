# ------------------------------------------------------------------------------
#  Build the client
# ------------------------------------------------------------------------------
FROM node:22-alpine AS build

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .

# The client talks to the API through its own origin at /api, which nginx
# proxies, so no API base URL is baked into the bundle.
RUN npm run build


# ------------------------------------------------------------------------------
#  Serve it, and proxy /api to the API
# ------------------------------------------------------------------------------
FROM nginx:1.29-alpine

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD wget -q --spider http://localhost/ || exit 1
