import { NativeTabs } from 'expo-router/native-tabs';
import { useEffect, useState } from 'react';
import { AppState } from 'react-native';
import { useTheme } from '@/theme';

// The Today tab follows the phone's own clock: sunrise in the morning, sun by
// day, sunset in the evening, moon at night. It matches the greeting on that
// screen and is rechecked whenever the app comes back to the front.
function iconForNow(now = new Date()) {
  const h = now.getHours();
  if (h >= 5 && h < 9) return { sf: 'sunrise', md: 'wb_twilight' };
  if (h >= 9 && h < 17) return { sf: 'sun.max', md: 'wb_sunny' };
  if (h >= 17 && h < 20) return { sf: 'sunset', md: 'wb_twilight' };
  return { sf: 'moon.stars', md: 'bedtime' };
}

// The platform's own tab bar. Tabs are peers, so nothing slides between them.
export default function Tabs() {
  const t = useTheme();
  const [today, setToday] = useState(iconForNow);
  useEffect(() => {
    const sub = AppState.addEventListener('change', (state) => state === 'active' && setToday(iconForNow()));
    const timer = setInterval(() => setToday(iconForNow()), 10 * 60 * 1000);
    return () => {
      sub.remove();
      clearInterval(timer);
    };
  }, []);
  return (
    <NativeTabs tintColor={t.ember}>
      <NativeTabs.Trigger name="index">
        <NativeTabs.Trigger.Icon sf={{ default: today.sf as any, selected: `${today.sf}.fill` as any }} md={today.md as any} />
        <NativeTabs.Trigger.Label>Today</NativeTabs.Trigger.Label>
      </NativeTabs.Trigger>
      <NativeTabs.Trigger name="chats">
        <NativeTabs.Trigger.Icon sf={{ default: 'bubble.left', selected: 'bubble.left.fill' }} md="chat_bubble" />
        <NativeTabs.Trigger.Label>Chats</NativeTabs.Trigger.Label>
      </NativeTabs.Trigger>
      <NativeTabs.Trigger name="memory">
        <NativeTabs.Trigger.Icon sf={{ default: 'heart.text.square', selected: 'heart.text.square.fill' }} md="favorite" />
        <NativeTabs.Trigger.Label>Memory</NativeTabs.Trigger.Label>
      </NativeTabs.Trigger>
      <NativeTabs.Trigger name="you">
        <NativeTabs.Trigger.Icon sf={{ default: 'person.crop.circle', selected: 'person.crop.circle.fill' }} md="account_circle" />
        <NativeTabs.Trigger.Label>You</NativeTabs.Trigger.Label>
      </NativeTabs.Trigger>
    </NativeTabs>
  );
}
