// @vitest-environment jsdom
/** The kanban board list carries only the start of a long text. This drives the
 *  REAL plugin file: a card opened from that list must be edited from its own
 *  whole text, and a late list of previews must not replace the whole texts a
 *  search is looking through. */
import { readFileSync } from "node:fs";
import path from "node:path";
import React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const WHOLE = `${"The start of a long text. ".repeat(20)}needle`;
const file = path.resolve(__dirname, "../../../plugins/kanban/dashboard/dist/index.js");

type Answer = { url: string; send: () => void };
let held: Answer[] | null;
let sent: { url: string; init?: RequestInit }[];
let root: Root;
let host: HTMLDivElement;

const board = (full: boolean) => ({
  columns: ["todo", "ready"].map((name) => ({
    name,
    tasks: name === "todo" ? [{ id: "t_1", title: "First card", status: name, body: full ? WHOLE : WHOLE.slice(0, 200) }] : [],
  })),
  tenants: [], assignees: [], latest_event_id: 1, now: 1,
});

function fetchJSON(url: string, init?: RequestInit): Promise<unknown> {
  sent.push({ url, init });
  if (/\/board(\?|$)/.test(url)) {
    const answer = board(url.includes("body=full"));
    if (!held) return Promise.resolve(answer);
    return new Promise((resolve) => held!.push({ url, send: () => resolve(answer) }));
  }
  if (/\/tasks\/t_1(\?|$)/.test(url)) {
    return Promise.resolve({
      task: { id: "t_1", title: "First card", status: "todo", body: WHOLE },
      comments: [], events: [], attachments: [], runs: [], links: { parents: [], children: [] },
    });
  }
  if (/\/boards(\?|$)/.test(url)) return Promise.resolve({ boards: [{ slug: "default", name: "Default" }], current: "default" });
  return Promise.resolve({});
}

const plain = (tag: string) => ({ children, onClick, onChange, value, placeholder, className, title }: Record<string, never>) =>
  React.createElement(tag, { onClick, onChange, value, placeholder, className, title }, children);
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)); });
const texts = () => host.textContent ?? "";

function type(el: HTMLInputElement | HTMLTextAreaElement, value: string) {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value")!.set!.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

beforeEach(async () => {
  held = null;
  sent = [];
  let Page: React.ComponentType | undefined;
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  Object.assign(window, {
    __HERMES_PLUGIN_SDK__: {
      React,
      hooks: React,
      components: {
        Card: plain("div"), CardContent: plain("div"), Badge: plain("span"), Button: plain("button"),
        Input: plain("input"), Label: plain("label"), Select: plain("div"), SelectOption: plain("div"),
      },
      utils: { cn: (...c: unknown[]) => c.filter(Boolean).join(" "), timeAgo: () => "" },
      fetchJSON,
      buildWsUrl: () => new Promise(() => {}),
    },
    __HERMES_PLUGINS__: { register: (_name: string, page: React.ComponentType) => { Page = page; } },
  });
  new Function(readFileSync(file, "utf8"))();
  host = document.body.appendChild(document.createElement("div"));
  root = createRoot(host);
  await act(async () => root.render(React.createElement(Page!)));
  await settle();
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
});

const card = () => [...host.querySelectorAll<HTMLElement>("*")].filter((e) => e.textContent === "First card").pop();
const button = (label: string) => [...host.querySelectorAll("button")].find((b) => b.textContent === label)!;

it("editing a card opened from a list of previews saves the whole text", async () => {
  expect(sent.some((s) => /\/board(\?|$)/.test(s.url) && !s.url.includes("body=full"))).toBe(true);
  await act(async () => card()!.click());
  await settle();
  await act(async () => host.querySelector<HTMLElement>('[title="Edit description"]')!.click());
  const box = [...host.querySelectorAll("textarea")].find((t) => t.value.startsWith("The start"))!;
  expect(box.value).toBe(WHOLE);
  await act(async () => type(box, `${WHOLE} and more`));
  await act(async () => button("Save").click());
  const patch = sent.find((s) => s.init?.method === "PATCH")!;
  expect(patch.url).toContain("/tasks/t_1");
  expect(JSON.parse(String(patch.init!.body))).toEqual({ body: `${WHOLE} and more` });
});

it("a late list of previews does not replace the whole texts of a search", async () => {
  held = [];
  const search = [...host.querySelectorAll("input")].find((i) => /search|filter/i.test(i.placeholder))!;
  await act(async () => type(search, "x"));
  await act(async () => type(search, "")); // asks for previews again
  await act(async () => type(search, "needle")); // and for the whole texts
  const [, previews, whole] = held;
  expect([previews.url.includes("body=full"), whole.url.includes("body=full")]).toEqual([false, true]);
  await act(async () => whole.send());
  await settle();
  expect(texts()).toContain("First card");
  await act(async () => previews.send());
  await settle();
  expect(texts()).toContain("First card");
});
