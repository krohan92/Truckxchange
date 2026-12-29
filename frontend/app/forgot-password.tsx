import React, { useState } from "react";
import { View, StyleSheet } from "react-native";
import { KeyboardAwareScrollView } from "react-native-keyboard-controller";
import { useRouter } from "expo-router";
import { useSafeAreaInsets } from "react-native-safe-area-context";
import { apiFetch } from "@/src/api/client";
import { Btn, Field, Txt, Display, Icon } from "@/src/ui";
import { colors, spacing, radius, type } from "@/src/theme";

export default function ForgotPassword() {
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const [step, setStep] = useState<"email" | "code" | "done">("email");
  const [email, setEmail] = useState("");
  const [code, setCode] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [info, setInfo] = useState("");

  const sendCode = async () => {
    setError("");
    setInfo("");
    if (!email.trim()) { setError("Enter your email address."); return; }
    setBusy(true);
    try {
      await apiFetch("/auth/forgot-password", { method: "POST", auth: false, body: { email: email.trim() } });
      setStep("code");
      setInfo("If an account exists for that email, we've sent a 6-digit code. It expires in 15 minutes.");
    } catch (e: any) {
      setError(e.message || "Something went wrong. Try again.");
    } finally {
      setBusy(false);
    }
  };

  const reset = async () => {
    setError("");
    if (code.trim().length !== 6) { setError("Enter the 6-digit code from your email."); return; }
    if (password.length < 8) { setError("Password must be at least 8 characters."); return; }
    setBusy(true);
    try {
      await apiFetch("/auth/reset-password", { method: "POST", auth: false, body: { email: email.trim(), code: code.trim(), password } });
      setStep("done");
    } catch (e: any) {
      setError(e.message || "Could not reset password.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <KeyboardAwareScrollView
      style={{ flex: 1, backgroundColor: colors.surface }}
      contentContainerStyle={{ padding: spacing.xl, paddingTop: insets.top + spacing.xl, paddingBottom: insets.bottom + spacing.xxl, gap: spacing.lg }}
      keyboardShouldPersistTaps="handled"
    >
      <Display size={type.huge}>RESET PASSWORD</Display>

      {step === "email" && (
        <>
          <Txt color={colors.onSurfaceSecondary}>Enter the email you signed up with and we'll send you a 6-digit code.</Txt>
          <Field label="Email" placeholder="you@example.com" autoCapitalize="none" keyboardType="email-address" value={email} onChangeText={setEmail} testID="forgot-email" />
          {error ? <Txt color={colors.error} size={type.sm}>{error}</Txt> : null}
          <Btn title="Send code" onPress={sendCode} loading={busy} testID="forgot-send" />
        </>
      )}

      {step === "code" && (
        <>
          {info ? <Txt color={colors.onSurfaceSecondary}>{info}</Txt> : null}
          <Field label="6-digit code" placeholder="123456" keyboardType="number-pad" maxLength={6} value={code} onChangeText={setCode} testID="forgot-code" />
          <Field label="New password (8+ characters)" secureTextEntry value={password} onChangeText={setPassword} testID="forgot-password" />
          {error ? <Txt color={colors.error} size={type.sm}>{error}</Txt> : null}
          <Btn title="Set new password" onPress={reset} loading={busy} testID="forgot-reset" />
          <Btn title="Send a new code" variant="ghost" onPress={sendCode} disabled={busy} />
        </>
      )}

      {step === "done" && (
        <View style={styles.doneBox}>
          <Icon name="check-circle" size={28} color={colors.brand} />
          <Txt weight="bold">Password updated. You can sign in now.</Txt>
        </View>
      )}

      <Btn title={step === "done" ? "Back to sign in" : "Cancel"} variant={step === "done" ? "primary" : "ghost"} onPress={() => router.replace("/auth")} testID="forgot-back" />
    </KeyboardAwareScrollView>
  );
}

const styles = StyleSheet.create({
  doneBox: { flexDirection: "row", alignItems: "center", gap: spacing.md, backgroundColor: colors.surfaceSecondary, padding: spacing.lg, borderRadius: radius.md },
});
