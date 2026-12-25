import React, { useState } from "react";
import { View, StyleSheet, Pressable, ScrollView, Modal, Platform } from "react-native";
import { CameraView, useCameraPermissions } from "expo-camera";
import { Image } from "expo-image";
import * as ImagePicker from "expo-image-picker";
import * as Location from "expo-location";
import { KeyboardAwareScrollView } from "react-native-keyboard-controller";
import { useRouter } from "expo-router";
import { useSafeAreaInsets } from "react-native-safe-area-context";
import { apiFetch, uploadFile, fileUrl } from "@/src/api/client";
import { Txt, Display, Field, Btn, Icon, Chip } from "@/src/ui";
import { colors, spacing, radius, type } from "@/src/theme";
import { goBack } from "@/src/nav";

const TRUCK_CATS = ["Sleeper", "Day Cab", "Semi", "Box", "Flatbed Truck", "Dump Truck", "Tow Truck", "Cab & Chassis"];
const TRAILER_CATS = ["Flatbed", "Reefer", "Dry Van", "Lowboy"];

export default function CreateListing() {
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const [title, setTitle] = useState("");
  const [kind, setKind] = useState<"truck" | "trailer">("truck");
  const [category, setCategory] = useState("Semi");
  const CATS = kind === "truck" ? TRUCK_CATS : TRAILER_CATS;
  const [location, setLocation] = useState("");
  const [coords, setCoords] = useState<{ latitude: number; longitude: number } | null>(null);
  const [locBusy, setLocBusy] = useState(false);
  const [locError, setLocError] = useState("");

  const useCurrentLocation = async () => {
    setLocError("");
    setLocBusy(true);
    try {
      const { status } = await Location.requestForegroundPermissionsAsync();
      if (status !== "granted") {
        setLocError("Location permission denied — you can still type the location manually.");
        return;
      }
      const pos = await Location.getCurrentPositionAsync({ accuracy: Location.Accuracy.Balanced });
      setCoords({ latitude: pos.coords.latitude, longitude: pos.coords.longitude });
      const places = await Location.reverseGeocodeAsync(pos.coords);
      if (places?.[0]) {
        const p = places[0];
        setLocation([p.city, p.region].filter(Boolean).join(", ") || location);
      }
    } catch (e: any) {
      setLocError("Couldn't get your location — you can still type it manually.");
    } finally {
      setLocBusy(false);
    }
  };
  const [rate, setRate] = useState("");
  const [dailyRateInput, setDailyRateInput] = useState("");
  const [includedMiles, setIncludedMiles] = useState("");
  const [refuelFee, setRefuelFee] = useState("");
  const [year, setYear] = useState("");
  const [make, setMake] = useState("");
  const [capacity, setCapacity] = useState("");
  const [mileage, setMileage] = useState("");
  const [description, setDescription] = useState("");
  const [dot, setDot] = useState("");
  const [pickupAddress, setPickupAddress] = useState("");
  const [cancellationPolicy, setCancellationPolicy] = useState<"flexible" | "moderate" | "strict">("moderate");
  const [pickupInstructions, setPickupInstructions] = useState("");
  const [accessCode, setAccessCode] = useState("");
  const [mc, setMc] = useState("");
  const [vin, setVin] = useState("");
  const [plate, setPlate] = useState("");
  const [insProvider, setInsProvider] = useState("");
  const [insPolicy, setInsPolicy] = useState("");
  const [insExpiry, setInsExpiry] = useState("");
  const [photos, setPhotos] = useState<string[]>([]);
  const [uploading, setUploading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [vinLoading, setVinLoading] = useState(false);

  const decodeVin = async (override?: string) => {
    const v = (typeof override === "string" ? override : vin).trim().toUpperCase();
    if (v.length !== 17) { setError("VIN must be exactly 17 characters"); return; }
    setError("");
    setVinLoading(true);
    try {
      const data = await apiFetch<{ year: string; make: string; model: string; body_class: string; error_text: string }>(`/vin/${v}`, { auth: false });
      if (!data.year && !data.make) {
        setError(data.error_text || "No details found for that VIN — you can still enter fields manually");
        return;
      }
      if (data.year) setYear(data.year);
      if (data.make) setMake(data.make);
      if (data.model && !title.trim()) setTitle(`${data.year} ${data.make} ${data.model}`.trim());
    } catch (e: any) {
      setError(e.message || "VIN lookup failed");
    } finally {
      setVinLoading(false);
    }
  };

  // ---- scan-to-fill: VIN barcode and insurance card ----
  const [scanningVin, setScanningVin] = useState(false);
  const vinScanned = React.useRef(false);
  const [camPerm, requestCamPerm] = useCameraPermissions();
  const [insScanBusy, setInsScanBusy] = useState(false);
  const [insScanMsg, setInsScanMsg] = useState("");

  const openVinScanner = async () => {
    setError("");
    if (!camPerm?.granted) {
      const r = await requestCamPerm();
      if (!r.granted) { setError("Camera access is blocked. Enable it in Settings to scan."); return; }
    }
    vinScanned.current = false;
    setScanningVin(true);
  };

  const onVinCode = (data: string) => {
    if (vinScanned.current) return;
    const m = (data || "").toUpperCase().replace(/[^A-Z0-9]/g, " ").match(/[A-HJ-NPR-Z0-9]{17}/);
    if (!m) return; // keep scanning until a real VIN is seen
    vinScanned.current = true;
    setScanningVin(false);
    setVin(m[0]);
    decodeVin(m[0]);
  };

  const scanInsurance = async () => {
    setError("");
    setInsScanMsg("");
    try {
      const perm = await ImagePicker.requestCameraPermissionsAsync();
      if (!perm.granted) { setError("Camera access is blocked. Enable it in Settings to scan."); return; }
      const res = await ImagePicker.launchCameraAsync({ mediaTypes: ["images"], quality: 0.7, base64: true });
      if (res.canceled || !res.assets?.[0]?.base64) return;
      setInsScanBusy(true);
      const out = await apiFetch<{ readable: boolean; provider: string; policy_number: string; expiry_date: string; expired: boolean }>(
        "/extract/insurance", { method: "POST", body: { image_base64: res.assets[0].base64 } }
      );
      if (!out.readable) { setError("Couldn't read that document. Retake a clear, well-lit photo of your insurance card."); return; }
      if (out.provider) setInsProvider(out.provider);
      if (out.policy_number) setInsPolicy(out.policy_number);
      if (out.expiry_date) setInsExpiry(out.expiry_date);
      setInsScanMsg(out.expired
        ? "This policy appears to be expired. Please add a current policy."
        : "Filled in from your card. Please check the details before publishing.");
    } catch (e: any) {
      setError(e.message || "Scan failed");
    } finally {
      setInsScanBusy(false);
    }
  };

  const pickPhoto = async () => {
    const res = await ImagePicker.launchImageLibraryAsync({ mediaTypes: ["images"], quality: 0.7, allowsMultipleSelection: true, selectionLimit: 6 });
    if (res.canceled || !res.assets?.length) return;
    setUploading(true);
    try {
      for (const a of res.assets) {
        const path = await uploadFile(a.uri, a.fileName || "rig.jpg", a.mimeType || "image/jpeg");
        setPhotos((p) => [...p, path]);
      }
    } catch (e: any) { setError("Photo upload failed"); }
    finally { setUploading(false); }
  };

  const submit = async () => {
    setError("");
    if (!title.trim() || !location.trim() || !rate) { setError("Title, location and price per mile are required"); return; }
    if (!dot.trim() || !insProvider.trim() || !insPolicy.trim() || !insExpiry.trim()) {
      setError("DOT number and insurance details are required for compliance");
      return;
    }
    setBusy(true);
    try {
      await apiFetch("/listings", {
        method: "POST",
        body: {
          title, kind, category, location,
          latitude: coords?.latitude ?? null,
          longitude: coords?.longitude ?? null,
          price_per_mile: parseFloat(rate) || 0,
          daily_rate: dailyRateInput ? parseFloat(dailyRateInput) : 0,
          included_miles_per_day: includedMiles ? parseFloat(includedMiles) : null,
          refuel_fee: refuelFee ? parseFloat(refuelFee) : null,
          year: year ? parseInt(year, 10) : null,
          make, capacity, description,
          mileage: mileage ? parseInt(mileage.replace(/,/g, ""), 10) : null,
          photos,
          pickup_address: pickupAddress,
          pickup_instructions: pickupInstructions,
          access_code: accessCode,
          cancellation_policy: cancellationPolicy,
          dot_number: dot, mc_number: mc, vin, plate,
          insurance_provider: insProvider, insurance_policy: insPolicy, insurance_expiry: insExpiry,
        },
      });
      goBack(router);
    } catch (e: any) { setError(e.message || ""); }
    finally { setBusy(false); }
  };

  const needsSubscription = /subscription|plan allows/i.test(error);

  return (
    <View style={styles.container}>
      <View style={[styles.header, { paddingTop: insets.top + spacing.sm }]}>
        <Pressable testID="back-btn" onPress={() => goBack(router)} style={styles.iconBtn}><Icon name="chevron-left" size={26} color={colors.onSurface} /></Pressable>
        <Display size={type.xl}>LIST A RIG</Display>
        <View style={{ width: 40 }} />
      </View>
      <KeyboardAwareScrollView bottomOffset={24} contentContainerStyle={{ padding: spacing.lg, gap: spacing.lg, paddingBottom: insets.bottom + spacing.xxl }} showsVerticalScrollIndicator={false}>
        <View style={{ gap: spacing.sm }}>
          <Txt size={type.sm} color={colors.onSurfaceSecondary} weight="medium">Photos {photos.length ? `(${photos.length})` : ""}</Txt>
          <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={{ gap: spacing.sm }}>
            {photos.map((p, i) => (
              <View key={p} style={styles.thumbWrap}>
                <Image source={{ uri: fileUrl(p) }} style={StyleSheet.absoluteFill} contentFit="cover" />
                <Pressable testID={`remove-photo-${i}`} onPress={() => setPhotos((arr) => arr.filter((x) => x !== p))} style={styles.removeThumb}>
                  <Icon name="close" size={14} color={colors.onScrim} />
                </Pressable>
              </View>
            ))}
            <Pressable testID="pick-photo" onPress={pickPhoto} style={styles.addTile}>
              <Icon name={uploading ? "progress-upload" : "camera-plus"} size={28} color={colors.onSurfaceSecondary} />
              <Txt size={type.sm} color={colors.onSurfaceSecondary}>{uploading ? "Uploading…" : "Add"}</Txt>
            </Pressable>
          </ScrollView>
        </View>

        <View style={{ flexDirection: "row", gap: spacing.md }}>
          {(["truck", "trailer"] as const).map((k) => (
            <Pressable key={k} testID={`kind-${k}`} onPress={() => { setKind(k); setCategory(k === "truck" ? TRUCK_CATS[0] : TRAILER_CATS[0]); }} style={[styles.kindBtn, kind === k && styles.kindActive]}>
              <Icon name={k === "truck" ? "truck" : "truck-trailer"} size={22} color={kind === k ? colors.brand : colors.onSurfaceSecondary} />
              <Txt weight="bold" color={kind === k ? colors.onSurface : colors.onSurfaceSecondary}>{k === "truck" ? "Truck" : "Trailer"}</Txt>
            </Pressable>
          ))}
        </View>

        <View style={{ gap: spacing.sm }}>
          <Txt size={type.sm} color={colors.onSurfaceSecondary} weight="medium">Category</Txt>
          <View style={{ flexDirection: "row", flexWrap: "wrap", gap: spacing.sm }}>
            {CATS.map((c) => <Chip key={c} label={c} active={category === c} onPress={() => setCategory(c)} />)}
          </View>
        </View>

        <Field label="Title" placeholder="e.g. Freightliner Cascadia Sleeper" value={title} onChangeText={setTitle} testID="input-title" />
        <View style={{ flexDirection: "row", gap: spacing.md }}>
          <View style={{ flex: 1 }}><Field label="Daily rate ($)" placeholder="320" keyboardType="decimal-pad" value={dailyRateInput} onChangeText={setDailyRateInput} testID="input-daily-rate" /></View>
          <View style={{ flex: 1 }}><Field label="Included miles/day" placeholder="500" keyboardType="number-pad" value={includedMiles} onChangeText={setIncludedMiles} testID="input-included-miles" /></View>
        </View>
        <View style={{ flexDirection: "row", gap: spacing.md }}>
          <View style={{ flex: 1 }}><Field label="Overage rate ($/mi)" placeholder="2.20" keyboardType="decimal-pad" value={rate} onChangeText={setRate} testID="input-rate" /></View>
          <View style={{ flex: 1 }}><Field label="Year" placeholder="2022" keyboardType="number-pad" value={year} onChangeText={setYear} /></View>
        </View>
        <Field label="Refuel fee ($, optional)" placeholder="75" keyboardType="decimal-pad" value={refuelFee} onChangeText={setRefuelFee} testID="input-refuel-fee" />
        <Txt size={type.sm} color={colors.onSurfaceSecondary}>Charged automatically if the rig comes back with less fuel than it left with.</Txt>
        <View style={{ flexDirection: "row", gap: spacing.md, alignItems: "flex-end" }}>
          <View style={{ flex: 1 }}><Field label="Location" placeholder="City, State" value={location} onChangeText={setLocation} testID="input-location" /></View>
          <Btn title={locBusy ? "Locating…" : "Use My Location"} variant="secondary" icon="crosshairs-gps" onPress={useCurrentLocation} loading={locBusy} />
        </View>
        {locError ? <Txt size={type.sm} color={colors.error}>{locError}</Txt> : coords ? <Txt size={type.sm} color={colors.onSurfaceSecondary}>Pinned so renters can find this rig by "Near Me" search.</Txt> : null}

        <Txt size={type.sm} color={colors.onSurfaceSecondary} weight="medium" style={{ marginTop: spacing.md }}>Pickup Details</Txt>
        <Txt size={type.sm} color={colors.onSurfaceSecondary}>Only shown to a renter after you approve their booking — not visible while browsing.</Txt>
        <Field label="Exact pickup address" placeholder="1200 Warehouse Rd, Dallas, TX" value={pickupAddress} onChangeText={setPickupAddress} testID="input-pickup-address" />
        <Field label="Pickup instructions (optional)" placeholder="Enter through the side gate, truck is parked in bay 4" value={pickupInstructions} onChangeText={setPickupInstructions} multiline testID="input-pickup-instructions" />
        <Field label="Access code / lockbox code (optional)" placeholder="e.g. gate code 4521" value={accessCode} onChangeText={setAccessCode} testID="input-access-code" />

        <Txt size={type.sm} color={colors.onSurfaceSecondary} weight="medium" style={{ marginTop: spacing.md }}>Cancellation Policy</Txt>
        <View style={{ flexDirection: "row", gap: spacing.sm }}>
          {(["flexible", "moderate", "strict"] as const).map((p) => (
            <Chip key={p} label={p.charAt(0).toUpperCase() + p.slice(1)} active={cancellationPolicy === p} onPress={() => setCancellationPolicy(p)} />
          ))}
        </View>
        <Txt size={type.sm} color={colors.onSurfaceSecondary}>
          {cancellationPolicy === "flexible" && "Full refund if cancelled 24+ hours before pickup."}
          {cancellationPolicy === "moderate" && "Full refund 5+ days before, 50% 1-5 days before, no refund inside 24 hours."}
          {cancellationPolicy === "strict" && "Full refund 14+ days before, 50% 7-14 days before, no refund inside 7 days."}
        </Txt>
        <View style={{ flexDirection: "row", gap: spacing.md }}>
          <View style={{ flex: 1 }}><Field label="Make" placeholder="Freightliner" value={make} onChangeText={setMake} /></View>
          <View style={{ flex: 1 }}><Field label="Capacity" placeholder="80,000 lb" value={capacity} onChangeText={setCapacity} /></View>
        </View>
        <Field label="Current mileage" placeholder="e.g. 450,000" keyboardType="number-pad" value={mileage} onChangeText={setMileage} />
        <Field label="Description" placeholder="Condition, features, extras…" value={description} onChangeText={setDescription} multiline />

        <View style={{ flexDirection: "row", alignItems: "center", gap: spacing.sm, marginTop: spacing.sm }}>
          <Icon name="shield-check" size={20} color={colors.brand} />
          <Display size={type.lg}>COMPLIANCE & SAFETY</Display>
        </View>
        <Txt size={type.sm} color={colors.onSurfaceSecondary}>Required — a rig cannot go live without a valid DOT number and active insurance.</Txt>
        <View style={{ flexDirection: "row", gap: spacing.md }}>
          <View style={{ flex: 1 }}><Field label="DOT number" placeholder="DOT-123456" value={dot} onChangeText={setDot} testID="input-dot" /></View>
          <View style={{ flex: 1 }}><Field label="MC number" placeholder="MC-654321" value={mc} onChangeText={setMc} /></View>
        </View>
        <View style={{ flexDirection: "row", gap: spacing.md, alignItems: "flex-end" }}>
          <View style={{ flex: 1 }}><Field label="VIN" placeholder="1FUJA6..." autoCapitalize="characters" maxLength={17} value={vin} onChangeText={setVin} /></View>
          <Btn title={vinLoading ? "Looking up…" : "Decode VIN"} variant="secondary" onPress={() => decodeVin()} loading={vinLoading} disabled={vin.trim().length !== 17} />
        </View>
        {Platform.OS !== "web" ? (
          <Btn title="Scan VIN barcode" icon="barcode-scan" variant="secondary" onPress={openVinScanner} testID="scan-vin-btn" />
        ) : null}
        <Txt size={type.sm} color={colors.onSurfaceSecondary}>Scan the barcode on the driver-door sticker, or type the 17-character VIN and tap Decode to auto-fill year and make.</Txt>
        <Field label="Plate" placeholder="TX-RIG100" autoCapitalize="characters" value={plate} onChangeText={setPlate} />
        {Platform.OS !== "web" ? (
          <Btn title="Scan insurance card to fill in" icon="camera" variant="secondary" onPress={scanInsurance} loading={insScanBusy} testID="scan-insurance-btn" />
        ) : null}
        {insScanMsg ? <Txt size={type.sm} color={colors.onSurfaceSecondary}>{insScanMsg}</Txt> : null}
        <Field label="Insurance provider" placeholder="e.g. Progressive Commercial" value={insProvider} onChangeText={setInsProvider} testID="input-ins-provider" />
        <View style={{ flexDirection: "row", gap: spacing.md }}>
          <View style={{ flex: 1 }}><Field label="Policy #" placeholder="POL-000123" value={insPolicy} onChangeText={setInsPolicy} testID="input-ins-policy" /></View>
          <View style={{ flex: 1 }}><Field label="Insurance expiry" placeholder="YYYY-MM-DD" value={insExpiry} onChangeText={setInsExpiry} testID="input-ins-expiry" /></View>
        </View>

        {error ? <Txt color={colors.error} size={type.sm}>{error}</Txt> : null}
        {needsSubscription ? (
          <Btn title="View Plans" icon="star-outline" variant="secondary" onPress={() => router.push("/subscribe")} testID="view-plans-btn" />
        ) : null}
        <Btn title="Publish Listing" icon="check" onPress={submit} loading={busy} testID="publish-btn" />
      </KeyboardAwareScrollView>

      <Modal visible={scanningVin} animationType="slide" onRequestClose={() => setScanningVin(false)}>
        <View style={{ flex: 1, backgroundColor: "#000" }}>
          <CameraView
            style={{ flex: 1 }}
            facing="back"
            barcodeScannerSettings={{ barcodeTypes: ["code39", "code128", "datamatrix", "qr", "pdf417"] }}
            onBarcodeScanned={(e) => onVinCode(e.data)}
          />
          <View style={{ position: "absolute", left: 0, right: 0, bottom: 0, padding: spacing.lg, gap: spacing.md, paddingBottom: insets.bottom + spacing.lg, backgroundColor: "rgba(0,0,0,0.6)" }}>
            <Txt weight="bold" color="#fff" style={{ textAlign: "center" }}>Point at the VIN barcode on the driver-door sticker</Txt>
            <Btn title="Cancel" variant="secondary" onPress={() => setScanningVin(false)} />
          </View>
        </View>
      </Modal>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1, backgroundColor: colors.surface },
  header: { flexDirection: "row", alignItems: "center", justifyContent: "space-between", paddingHorizontal: spacing.lg, paddingBottom: spacing.md },
  iconBtn: { width: 40, height: 40, borderRadius: radius.pill, backgroundColor: colors.surfaceSecondary, alignItems: "center", justifyContent: "center" },
  photoBox: { height: 180, borderRadius: radius.lg, borderWidth: 2, borderStyle: "dashed", borderColor: colors.borderStrong, backgroundColor: colors.surfaceSecondary, alignItems: "center", justifyContent: "center", overflow: "hidden" },
  thumbWrap: { width: 110, height: 110, borderRadius: radius.md, overflow: "hidden", backgroundColor: colors.surfaceTertiary },
  removeThumb: { position: "absolute", top: 4, right: 4, width: 24, height: 24, borderRadius: 12, backgroundColor: colors.scrim, alignItems: "center", justifyContent: "center" },
  addTile: { width: 110, height: 110, borderRadius: radius.md, borderWidth: 2, borderStyle: "dashed", borderColor: colors.borderStrong, backgroundColor: colors.surfaceSecondary, alignItems: "center", justifyContent: "center", gap: 4 },
  kindBtn: { flex: 1, flexDirection: "row", alignItems: "center", justifyContent: "center", gap: spacing.sm, paddingVertical: 14, borderRadius: radius.md, backgroundColor: colors.surfaceSecondary, borderWidth: 1, borderColor: colors.border },
  kindActive: { borderColor: colors.brand, backgroundColor: colors.brandTertiary },
});
