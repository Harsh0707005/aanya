# aanya for phones

The Expo (React Native) app for iPhone and Android. It talks to the same server as the desktop app.

## Run it

Needs Node 22.13 or newer (24.3+ also works). On Node 20 `expo start` crashes with `Promise.withResolvers is not a function`.

```bash
cd mobile
npm install
npx expo start          # then press i (iPhone simulator), a (Android) or scan the code with Expo Go
```

It uses `https://api.doitaanya.com` by default. To point it at a server on this computer:

```bash
EXPO_PUBLIC_API_URL=http://127.0.0.1:8010 npx expo start
```

## What is in it

| Screen | File | What it does |
| --- | --- | --- |
| Sign in / create account | `src/app/sign-in.tsx` | Email and password, the same accounts as the desktop app |
| Today | `src/app/(tabs)/index.tsx` | Greeting, things aanya looked into on her own, questions she needs answered, suggestions, recent chats |
| Chats | `src/app/(tabs)/chats.tsx` | All conversations. Hold one to delete it |
| Chat | `src/app/chat/[id].tsx` | Streamed replies, photos, spoken messages, question cards |
| Memory | `src/app/(tabs)/memory.tsx` | What she knows, with edit, confirm and forget. "Looking out for" lists what she checks on her own |
| You | `src/app/(tabs)/you.tsx` | Profile, connected apps, things she watches, this month's usage, sign out |

No office view and no task lists, tool names or logs. While she works the chat shows her mark and one plain line.

## Checks

```bash
npx tsc --noEmit
npx expo-doctor
```
