import { describe, expect, it } from "vitest";
import { NAV_GROUPS } from "@/components/layout/navGroups";
import { clearStoredApiKey, setStoredApiKey } from "@/lib/apiKey";
import { SETTINGS_TABS, settingsTab, settingsTabs } from "@/lib/settingsTabs";
import {
  homePage,
  navGroupsFor,
  normalizeUiSettings,
  readStoredUiSettings,
  storeUiSettings,
  UI_DEFAULTS,
  type UiSettings,
} from "@/lib/uiSettings";

/** Each group's entries as `label path`, the way the sidebar draws them. */
function nav(ui: UiSettings): Record<string, string[]> {
  return Object.fromEntries(navGroupsFor(NAV_GROUPS, ui).map((g) => [g.label, g.items.map((i) => `${i.label} ${i.path}`)]));
}

describe("the settings document's ui section, as the dashboard reads it (#177, #900)", () => {
  it("defaults to ops console with game and maps off and Overview as home when nothing is written", () => {
    expect(UI_DEFAULTS).toEqual({ game: false, home: "overview", maps: false });
    expect(homePage(UI_DEFAULTS)).toBe("overview");
    expect(nav(UI_DEFAULTS).Overview).toEqual(["Overview /"]);
    expect(nav(UI_DEFAULTS).Work).not.toContain("Maps /maps");
    expect(navGroupsFor(NAV_GROUPS, { game: true, home: "guild", maps: true })).toEqual(NAV_GROUPS);
  });

  it("opens on the Overview while the game is off, whatever home says", () => {
    expect(homePage({ game: false, home: "guild" })).toBe("overview");
    expect(homePage({ game: false, home: "overview" })).toBe("overview");
    expect(homePage({ game: true, home: "overview" })).toBe("overview");
  });

  it("leaves the game's entries out of the sidebar while it is off, with the Overview at /", () => {
    const groups = nav({ game: false, home: "guild" });
    expect(groups.Overview).toEqual(["Overview /"]);
    const every = Object.values(groups).flat().join(", ");
    expect(every).not.toMatch(/Guild|Achievements/);
    expect(Object.keys(groups), "every other section stays").toEqual(NAV_GROUPS.map((g) => g.label));
  });

  it("moves the guild to its own path while the Overview is the home", () => {
    expect(nav({ game: true, home: "overview" }).Overview).toEqual([
      "Guild /guild",
      "Overview /",
      "Achievements /achievements",
    ]);
  });

  it("reads only game: true as the game on, maps: true as maps on, and only guild as the guild home", () => {
    expect(normalizeUiSettings({ game: true, home: "guild", maps: true })).toEqual({
      game: true,
      home: "guild",
      maps: true,
    });
    expect(normalizeUiSettings({})).toEqual(UI_DEFAULTS);
    expect(normalizeUiSettings(null)).toEqual(UI_DEFAULTS);
    expect(normalizeUiSettings({ game: "true", home: "map", maps: "true" })).toEqual(UI_DEFAULTS);
  });

  it("drops the Game content tab while the game is off, and opens General for a link to it", () => {
    expect(settingsTabs(true)).toEqual([...SETTINGS_TABS]);
    expect(settingsTabs(false).map((t) => t.value)).not.toContain("game");
    expect(settingsTab("game", true).value).toBe("game");
    expect(settingsTab("game", false).value).toBe("general");
    expect(settingsTab("policy", false).value).toBe("policy");
  });
});

describe("the kept ui answer is the caller's (ADR 0029)", () => {
  it("is forgotten when the browser signs in with another key, or signs out", () => {
    storeUiSettings({ game: false, home: "guild", maps: false });
    expect(readStoredUiSettings(), "the answer is kept for the next visit").toEqual({
      game: false,
      home: "guild",
      maps: false,
    });
    setStoredApiKey("key-000000000001");
    expect(
      readStoredUiSettings(),
      "another key may read other organizations' values, so its first view waits for its own answer",
    ).toBeUndefined();
    storeUiSettings({ game: true, home: "overview" });
    clearStoredApiKey();
    expect(readStoredUiSettings(), "signing out forgets it too").toBeUndefined();
  });
});
