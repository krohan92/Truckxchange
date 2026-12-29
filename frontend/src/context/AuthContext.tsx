import React, { createContext, useContext, useEffect, useState, useCallback } from "react";
import { apiFetch, setToken, clearToken, getToken } from "@/src/api/client";

export type User = {
  id: string;
  name: string;
  email: string;
  role: "renter" | "owner" | "vendor" | "admin";
  license_verified: boolean;
  insurance_verified: boolean;
  license_info?: any;
  insurance_info?: any;
  license_status?: "not_submitted" | "verified" | "rejected" | "expired" | "resubmission_requested";
  insurance_status?: "not_submitted" | "verified" | "rejected" | "expired" | "resubmission_requested";
  license_note?: string | null;
  insurance_note?: string | null;
  favorite_listing_ids?: string[];
  renter_rating?: number;
  renter_rating_count?: number;
  driver_profile?: {
    open_to_work?: boolean;
    years_experience?: number;
    cdl_class?: string;
    endorsements?: string[];
    equipment_experience?: string[];
    availability?: string;
    bio?: string;
    home_state?: string;
    phone_number?: string;
    resume_path?: string;
    last_location?: { type: "Point"; coordinates: [number, number] };
    last_location_at?: string;
  };
  has_password?: boolean;
  subscription_status?: "none" | "active" | "past_due" | "unpaid" | "incomplete_expired" | "canceled";
  subscription_tier?: "starter" | "growth" | "enterprise" | null;
};

type AuthCtx = {
  user: User | null;
  loading: boolean;
  login: (email: string, password: string) => Promise<void>;
  register: (name: string, email: string, password: string, role: string) => Promise<void>;
  loginWithApple: (p: { identityToken: string; authorizationCode?: string | null; fullName?: string; role?: string }) => Promise<void>;
  loginAs: (role: "renter" | "owner" | "vendor" | "admin") => Promise<void>;
  logout: () => Promise<void>;
  refresh: () => Promise<void>;
};

// Demo credentials exist only in development builds; production bundles ship none.
const SEED: Record<string, { email: string; password: string }> = __DEV__
  ? {
      renter: { email: "renter@rigrent.com", password: "Renter12345!" },
      owner: { email: "owner@rigrent.com", password: "Owner12345!" },
      vendor: { email: "vendor@rigrent.com", password: "Vendor12345!" },
      admin: { email: "admin@rigrent.com", password: "Admin12345!" },
    }
  : {};

const Ctx = createContext<AuthCtx>(null as any);
export const useAuth = () => useContext(Ctx);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(true);

  const bootstrap = useCallback(async () => {
    try {
      const token = await getToken();
      if (token) {
        const me = await apiFetch<User>("/auth/me");
        setUser(me);
      }
    } catch {
      await clearToken();
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    bootstrap();
  }, [bootstrap]);

  const login = async (email: string, password: string) => {
    const res = await apiFetch<{ token: string; user: User }>("/auth/login", {
      method: "POST",
      auth: false,
      body: { email, password },
    });
    await setToken(res.token);
    setUser(res.user);
  };

  const loginAs = async (role: "renter" | "owner" | "vendor" | "admin") => {
    const creds = SEED[role];
    if (!creds) throw new Error("Quick access is not available");
    await login(creds.email, creds.password);
  };

  const register = async (name: string, email: string, password: string, role: string) => {
    const res = await apiFetch<{ token: string; user: User }>("/auth/register", {
      method: "POST",
      auth: false,
      body: { name, email, password, role },
    });
    await setToken(res.token);
    setUser(res.user);
  };

  const loginWithApple = async (p: { identityToken: string; authorizationCode?: string | null; fullName?: string; role?: string }) => {
    const res = await apiFetch<{ token: string; user: User }>("/auth/apple", {
      method: "POST",
      auth: false,
      body: {
        identity_token: p.identityToken,
        authorization_code: p.authorizationCode || undefined,
        full_name: p.fullName || undefined,
        role: p.role || undefined,
      },
    });
    await setToken(res.token);
    setUser(res.user);
  };

  const logout = async () => {
    await clearToken();
    setUser(null);
  };

  const refresh = async () => {
    try {
      const me = await apiFetch<User>("/auth/me");
      setUser(me);
    } catch {}
  };

  return (
    <Ctx.Provider value={{ user, loading, login, register, loginWithApple, loginAs, logout, refresh }}>
      {children}
    </Ctx.Provider>
  );
}
