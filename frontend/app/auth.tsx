import React, { useState } from "react";
import { View, StyleSheet, Pressable, Dimensions, Linking, Platform } from "react-native";
import * as AppleAuthentication from "expo-apple-authentication";
import { Image } from "expo-image";
import { LinearGradient } from "expo-linear-gradient";
import { KeyboardAwareScrollView } from "react-native-keyboard-controller";
import { useRouter } from "expo-router";
import { useSafeAreaInsets } from "react-native-safe-area-context";
import * as Haptics from "expo-haptics";
import { useTranslation } from "react-i18next";
import { setLanguage, SUPPORTED_LANGUAGES, SupportedLanguage } from "@/src/i18n";
import { useAuth } from "@/src/context/AuthContext";
import { Btn, Field, Txt, Display, Icon } from "@/src/ui";
import { PRIVACY_POLICY_URL } from "@/src/legal";
import { colors, spacing, radius, fonts, type } from "@/src/theme";

const HERO = "https://images.unsplash.com/photo-1778103617525-76877c583fa5?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200";
const { height } = Dimensions.get("window");

export default function Auth() {
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const { t, i18n } = useTranslation();
  const { login, register, loginAs, loginWithApple } = useAuth();
  const [applePending, setApplePending] = useState<{ identityToken: string; authorizationCode?: string | null; fullName?: string } | null>(null);
  const [mode, setMode] = useState<"login" | "register">("login");
  const [role, setRole] = useState("renter");
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const ROLES = [
    { key: "renter", label: t("auth.roleTrucker"), desc: t("auth.roleTruckerDesc"), icon: "steering" },
    { key: "owner", label: t("auth.roleOwner"), desc: t("auth.roleOwnerDesc"), icon: "truck" },
    { key: "vendor", label: t("auth.roleVendor"), desc: t("auth.roleVendorDesc"), icon: "wrench" },
  ];

  const quick = async (r: "renter" | "owner" | "vendor" | "admin") => {
    setError("");
    setBusy(true);
    try {
      await loginAs(r);
      Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium).catch(() => {});
      router.replace("/(tabs)");
    } catch (e: any) {
      setError(e.message || t("auth.errorGeneric"));
    } finally {
      setBusy(false);
    }
  };

  const finishApple = async (cred: { identityToken: string; authorizationCode?: string | null; fullName?: string }, chosenRole?: string) => {
    setError("");
    setBusy(true);
    try {
      await loginWithApple({ ...cred, role: chosenRole });
      setApplePending(null);
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
      router.replace("/(tabs)");
    } catch (e: any) {
      if (e?.message === "role_required") {
        // brand-new Apple account: ask what kind of account, then reuse this sign-in
        setApplePending(cred);
        setMode("register");
        setError("Choose your account type below, then tap Continue with Apple.");
      } else {
        setError(e.message || t("auth.errorGeneric"));
        Haptics.notificationAsync(Haptics.NotificationFeedbackType.Error).catch(() => {});
      }
    } finally {
      setBusy(false);
    }
  };

  const signInWithApple = async () => {
    setError("");
    try {
      const c = await AppleAuthentication.signInAsync({
        requestedScopes: [AppleAuthentication.AppleAuthenticationScope.FULL_NAME, AppleAuthentication.AppleAuthenticationScope.EMAIL],
      });
      if (!c.identityToken) throw new Error("Apple did not return a sign-in token.");
      const fullName = [c.fullName?.givenName, c.fullName?.familyName].filter(Boolean).join(" ");
      await finishApple(
        { identityToken: c.identityToken, authorizationCode: c.authorizationCode, fullName: fullName || undefined },
        mode === "register" ? role : undefined
      );
    } catch (e: any) {
      if (e?.code === "ERR_REQUEST_CANCELED") return; // user closed the Apple sheet
      setError(e?.message || t("auth.errorGeneric"));
    }
  };

  const submit = async () => {
    setError("");
    setBusy(true);
    try {
      if (mode === "login") {
        await login(email.trim(), password);
      } else {
        if (!name.trim()) throw new Error(t("auth.errorEnterName"));
        await register(name.trim(), email.trim(), password, role);
      }
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
      router.replace("/(tabs)");
    } catch (e: any) {
      setError(e.message || t("auth.errorGeneric"));
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Error).catch(() => {});
    } finally {
      setBusy(false);
    }
  };

  return (
    <View style={styles.container}>
      <View style={styles.hero}>
        <Image source={{ uri: HERO }} style={StyleSheet.absoluteFill} contentFit="cover" />
        <LinearGradient colors={[colors.scrim, colors.surface]} style={StyleSheet.absoluteFill} />
        <View style={[styles.brandRow, { top: insets.top + spacing.lg }]}>
          <View style={styles.logoBadge}>
            <Icon name="truck-fast" size={22} color={colors.onBrand} />
          </View>
          <Display size={type.xxl} style={{ letterSpacing: 1 }} color={colors.onScrim}>RIGRENT</Display>
        </View>
        <View style={[styles.langRow, { top: insets.top + spacing.lg }]}>
          {(["en", "es", "pa"] as SupportedLanguage[]).map((lang) => (
            <Pressable
              key={lang}
              testID={`lang-${lang}`}
              onPress={() => setLanguage(lang)}
              style={[styles.langBtn, i18n.language === lang && styles.langBtnActive]}
            >
              <Txt size={11} weight="bold" color={i18n.language === lang ? colors.onBrand : colors.onScrim}>
                {lang === "en" ? "EN" : lang === "es" ? "ES" : "ਪੰ"}
              </Txt>
            </Pressable>
          ))}
        </View>
      </View>

      <KeyboardAwareScrollView
        style={styles.sheet}
        contentContainerStyle={{ padding: spacing.xl, paddingBottom: insets.bottom + spacing.xxl, gap: spacing.lg }}
        bottomOffset={24}
        keyboardShouldPersistTaps="handled"
        showsVerticalScrollIndicator={false}
      >
        <View>
          <Display size={type.huge}>{mode === "login" ? t("auth.welcomeBack") : t("auth.joinFleet")}</Display>
          <Txt color={colors.onSurfaceSecondary} style={{ marginTop: 4 }}>
            {mode === "login" ? t("auth.signInSubtitle") : t("auth.registerSubtitle")}
          </Txt>
        </View>

        <View style={styles.toggle}>
          {(["login", "register"] as const).map((m) => (
            <Pressable key={m} testID={`mode-${m}`} onPress={() => setMode(m)} style={[styles.toggleBtn, mode === m && styles.toggleActive]}>
              <Txt weight="bold" color={mode === m ? colors.onBrand : colors.onSurfaceSecondary}>
                {m === "login" ? t("auth.signIn") : t("auth.createAccount")}
              </Txt>
            </Pressable>
          ))}
        </View>

        {mode === "register" && (
          <View style={{ gap: spacing.sm }}>
            <Txt size={type.sm} color={colors.onSurfaceSecondary} weight="medium">{t("auth.iAmA")}</Txt>
            <View style={{ flexDirection: "row", gap: spacing.sm }}>
              {ROLES.map((r) => (
                <Pressable
                  key={r.key}
                  testID={`role-${r.key}`}
                  onPress={() => {
                    setRole(r.key);
                    Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium).catch(() => {});
                  }}
                  style={[styles.roleCard, role === r.key && styles.roleActive]}
                >
                  <Icon name={r.icon} size={24} color={role === r.key ? colors.brand : colors.onSurfaceSecondary} />
                  <Txt weight="bold" size={type.base} color={role === r.key ? colors.onSurface : colors.onSurfaceSecondary}>{r.label}</Txt>
                  <Txt size={10} color={colors.onSurfaceSecondary} style={{ textAlign: "center" }}>{r.desc}</Txt>
                </Pressable>
              ))}
            </View>
          </View>
        )}

        {mode === "register" && !applePending && (
          <Field label={t("auth.fullName")} placeholder={t("auth.fullNamePlaceholder")} value={name} onChangeText={setName} testID="input-name" />
        )}
        {!applePending ? (
          <>
            <Field label={t("auth.email")} placeholder={t("auth.emailPlaceholder")} autoCapitalize="none" keyboardType="email-address" value={email} onChangeText={setEmail} testID="input-email" />
            <Field label={t("auth.password")} placeholder="••••••••" secureTextEntry value={password} onChangeText={setPassword} testID="input-password" />
          </>
        ) : null}

        {error ? (
          <View style={styles.errorBox}>
            <Icon name="alert-circle" size={16} color={colors.error} />
            <Txt color={colors.error} size={type.sm} style={{ flex: 1 }}>{error}</Txt>
          </View>
        ) : null}

        {mode === "login" ? (
          <Pressable testID="forgot-link" onPress={() => router.push("/forgot-password")} style={{ alignSelf: "flex-end", paddingVertical: 4 }}>
            <Txt size={type.sm} color={colors.brand} weight="bold">{t("auth.forgotPassword", "Forgot password?")}</Txt>
          </Pressable>
        ) : null}

        {applePending ? (
          <Btn title="Continue with Apple" icon="apple" onPress={() => finishApple(applePending, role)} loading={busy} testID="apple-continue" />
        ) : (
          <Btn title={mode === "login" ? t("auth.signIn") : t("auth.createAccount")} onPress={submit} loading={busy} testID="submit-auth" />
        )}

        {Platform.OS === "ios" && !applePending ? (
          <>
            <View style={styles.divider}>
              <View style={styles.line} />
              <Txt size={type.sm} color={colors.onSurfaceSecondary}>{t("auth.or", "or")}</Txt>
              <View style={styles.line} />
            </View>
            <AppleAuthentication.AppleAuthenticationButton
              buttonType={mode === "login" ? AppleAuthentication.AppleAuthenticationButtonType.SIGN_IN : AppleAuthentication.AppleAuthenticationButtonType.SIGN_UP}
              buttonStyle={AppleAuthentication.AppleAuthenticationButtonStyle.WHITE}
              cornerRadius={radius.md}
              style={{ height: 48 }}
              onPress={signInWithApple}
            />
          </>
        ) : null}

        {__DEV__ ? (
          <>
        <View style={styles.divider}>
          <View style={styles.line} />
          <Txt size={type.sm} color={colors.onSurfaceSecondary}>{t("auth.quickTestAccess")}</Txt>
          <View style={styles.line} />
        </View>
        <View style={{ flexDirection: "row", flexWrap: "wrap", gap: spacing.sm }}>
          {[
            { r: "renter", label: t("auth.roleTrucker"), icon: "steering" },
            { r: "owner", label: t("auth.roleOwner"), icon: "truck" },
            { r: "vendor", label: t("auth.roleVendor"), icon: "wrench" },
            { r: "admin", label: t("auth.roleAdmin"), icon: "shield-account" },
          ].map((q) => (
            <Pressable key={q.r} testID={`quick-${q.r}`} onPress={() => quick(q.r as any)} style={styles.quickBtn}>
              <Icon name={q.icon} size={18} color={colors.brand} />
              <Txt weight="bold" size={type.sm}>{q.label}</Txt>
            </Pressable>
          ))}
        </View>
          </>
        ) : null}

        <Pressable testID="privacy-link" onPress={() => Linking.openURL(PRIVACY_POLICY_URL).catch(() => {})} style={{ alignSelf: "center", padding: spacing.sm }}>
          <Txt size={type.sm} color={colors.onSurfaceSecondary} style={{ textDecorationLine: "underline" }}>Privacy Policy</Txt>
        </Pressable>
      </KeyboardAwareScrollView>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1, backgroundColor: colors.surface },
  hero: { height: height * 0.34 },
  brandRow: { position: "absolute", left: spacing.xl, flexDirection: "row", alignItems: "center", gap: spacing.sm },
  langRow: { position: "absolute", right: spacing.xl, flexDirection: "row", gap: 6 },
  langBtn: { width: 28, height: 28, borderRadius: radius.pill, backgroundColor: colors.scrim, alignItems: "center", justifyContent: "center", borderWidth: 1, borderColor: "rgba(255,255,255,0.2)" },
  langBtnActive: { backgroundColor: colors.brand, borderColor: colors.brand },
  logoBadge: { width: 38, height: 38, borderRadius: radius.md, backgroundColor: colors.brand, alignItems: "center", justifyContent: "center" },
  sheet: { flex: 1, marginTop: -spacing.xxl },
  toggle: { flexDirection: "row", backgroundColor: colors.surfaceSecondary, borderRadius: radius.md, padding: 4, borderWidth: 1, borderColor: colors.border },
  toggleBtn: { flex: 1, paddingVertical: 12, alignItems: "center", borderRadius: radius.sm },
  toggleActive: { backgroundColor: colors.brand },
  roleCard: {
    flex: 1, backgroundColor: colors.surfaceSecondary, borderRadius: radius.md, borderWidth: 1, borderColor: colors.border,
    padding: spacing.md, alignItems: "center", gap: 6, minHeight: 92, justifyContent: "center",
  },
  roleActive: { borderColor: colors.brand, backgroundColor: colors.brandTertiary },
  errorBox: { flexDirection: "row", alignItems: "center", gap: spacing.sm, backgroundColor: "rgba(239,68,68,0.1)", padding: spacing.md, borderRadius: radius.md },
  divider: { flexDirection: "row", alignItems: "center", gap: spacing.md, marginTop: spacing.sm },
  line: { flex: 1, height: 1, backgroundColor: colors.border },
  quickBtn: {
    flexGrow: 1, flexBasis: "47%", flexDirection: "row", alignItems: "center", justifyContent: "center", gap: spacing.sm,
    paddingVertical: 14, borderRadius: radius.md, backgroundColor: colors.surfaceSecondary, borderWidth: 1, borderColor: colors.border,
  },
});
