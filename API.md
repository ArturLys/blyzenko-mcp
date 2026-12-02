# Blyzenko Unofficial HTTP API Notes

Base URL: `https://delivery2.blyzenko.com.ua/api`

## Headers
- Guest catalog: `x-guest-token: ssazjWwAWP5s9uxKsCIMb3KfgZcH3xcSmZgFRjR68tdwgVhuzf82MTLq00cqLidp`
- Authenticated routes: `Authorization: <token>` (raw JWT/token as returned by `/auth/login-transition`)

## Authentication
1. `POST /auth/check-phone` `{"phone": "+380XXXXXXXXX"}` -> `{"exists": bool}`
2. `POST /auth/confirm` `{"phone": "+380XXXXXXXXX", "deviceId": "<uuid>"}` -> triggers SMS OTP
3. `POST /auth/login-transition` `{"phone": "+380XXXXXXXXX", "confirm": 1234, "deviceId": "<uuid>"}` -> returns `{"token": "...", "user": {...}}`
   Note: `confirm` must be an integer (`Number(otp)`).
4. `GET /auth/status` -> session check

## Catalog & Store Discovery
- `GET /stores/guest-catalog-v2` (guest) -> `{storeCatalog, catalog, catalogSyncId}`
- `GET /stores` (auth) -> list of stores (`_id` is 24-char Mongo ObjectId; `storeId` is numeric code)
- `GET /stores/radius?lat=...&lng=...` (auth) -> nearby stores
- `GET /stores/self/available` (auth) -> self-pickup stores
- `GET /stores/{_id}/catalog` (auth) -> store-specific `storeCatalog` (must pass Mongo `_id`)
- `GET /products/{productId}`, `GET /products/barcode?storeId=&barCode=`

## Calculation, Settings & Orders
- `GET /settings/global` (auth) -> delivery discounts, `packingPrice`, `selfPickupWaitMinutes`, operating hours
- `POST /orders/calculate` (auth) `{"storeId": "<_id>", "deliveryAction": "self", "bonusesToWriteOff": 0, "products": [{"productId": "...", "cashDeskId": ..., "quantity": 1, "price": ...}]}` (money returned in kopiykas)
- `POST /orders/calculate/cancel` (auth) `{}`
- `POST /orders` (auth) -> submit order (`delivery`: `"self"` / `"in-market"` / `"courier"`, `payment`: `"cash"` / `"card"`)
- `GET /users/{userId}/creatio` (auth) -> user profile, saved addresses, loyalty
- `GET /users/{userId}/orders`, `/users/{userId}/orders/active`, `GET /orders/{orderId}` (auth) -> customer orders
- `GET /orders/cancel-reasons`, `POST /orders/{orderId}/cancel` (auth)
- `GET /orders/{orderId}/receipt` (auth)

## Render Modes
- `format="md"`: compact Markdown tables including calculated `UAH/kg` or `UAH/L` unit pricing
- `format="html"`: semantic HTML tables (`<!DOCTYPE html>...`) with zero CSS/JS bloat
- `format="json"`: raw normalized payloads
