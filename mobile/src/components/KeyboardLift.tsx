import { useHeaderHeight } from 'expo-router/react-navigation';
import { useEffect, useState, type ReactNode } from 'react';
import { Keyboard, KeyboardAvoidingView, Platform, type StyleProp, type ViewStyle } from 'react-native';

// Keeps what is at the bottom of a screen (the message box, a Save button)
// above the keyboard. React Native's own view, so it also works in Expo Go.
// Under a navigation header the screen starts lower, and the lift has to
// allow for that or the box ends up behind the keyboard by the header's height.
export function KeyboardLift({ children, style, header = false }: { children: ReactNode; style?: StyleProp<ViewStyle>; header?: boolean }) {
  const headerHeight = useHeaderHeight();
  return (
    <KeyboardAvoidingView behavior="padding" keyboardVerticalOffset={header && Platform.OS === 'ios' ? headerHeight : 0} style={[{ flex: 1 }, style]}>
      {children}
    </KeyboardAvoidingView>
  );
}

export function useKeyboardOpen() {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const ios = Platform.OS === 'ios';
    const a = Keyboard.addListener(ios ? 'keyboardWillShow' : 'keyboardDidShow', () => setOpen(true));
    const b = Keyboard.addListener(ios ? 'keyboardWillHide' : 'keyboardDidHide', () => setOpen(false));
    return () => {
      a.remove();
      b.remove();
    };
  }, []);
  return open;
}
