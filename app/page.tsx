"use client";
import { useState } from "react";
import { getSupabase } from "../lib/supabase-browser";

export default function Home() {
  const [message, setMessage] = useState("");
  return <main>
    <h1>Linkoteq Labeling</h1>
    <p><a href="/structural-labeling">Visual QA</a> · <a href="/structural-labeling/regionkit">RegionKit</a></p>
    <form onSubmit={async event => {
      event.preventDefault();
      const client = getSupabase();
      if (!client) return setMessage("Configure the test Supabase project first.");
      const data = new FormData(event.currentTarget);
      event.currentTarget.reset();
      const {error} = await client.auth.signInWithPassword({
        email: String(data.get("email")).trim(), password: String(data.get("password"))
      });
      if (error) return setMessage("Sign-in failed. Check your test account.");
      window.location.assign("/structural-labeling");
    }}>
      <label>Test email <input name="email" type="email" required /></label>
      <label>Password <input name="password" type="password" required /></label>
      <button>Sign in</button>
    </form>
    <button onClick={async () => {
      const result = await getSupabase()?.auth.signOut({ scope: "local" });
      setMessage(result && !result.error ? "Signed out" : "Could not sign out");
    }}>Sign out</button>
    <p role="status">{message}</p>
  </main>;
}
