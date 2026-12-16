// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { api, type Order } from "../lib/api";
import { Blotter } from "./Blotter";

vi.mock("../desk", () => ({ useDesk: () => ({ accountId: 1 }) }));
vi.mock("../lib/live", () => ({ useQuote: () => undefined }));

const order = (extra: Partial<Order>) =>
  ({ id: 1, account_id: 1, symbol: "AAPL", side: "BUY", type: "LIMIT", shares: 3, limit_cents: 9_000, stop_cents: null, reserved_cents: 27_000,
    status: "OPEN", reason: null, created_at: 1_792_416_600, closed_at: null, expires_at: null, ...extra }) as Order;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function show(open: Order[], ended: Record<string, Order[]> = {}) {
  vi.spyOn(api, "orders").mockImplementation(async (_id, status = "OPEN") => (status === "OPEN" ? open : (ended[status] ?? [])));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Blotter portfolio={undefined} />
    </QueryClientProvider>,
  );
  return userEvent.setup();
}

describe("Blotter orders", () => {
  it("marks an open order that is good for the day, and when it ends", async () => {
    const user = show([order({ id: 1 }), order({ id: 2, symbol: "MSFT", expires_at: 1_792_440_000 })]);
    await user.click(await screen.findByRole("tab", { name: /Orders/ }));
    expect(await screen.findByText("limit, good for the day")).toBeTruthy();
    expect(screen.getByText("limit")).toBeTruthy();
    expect(screen.getAllByText(/^ends /)).toHaveLength(1);
  });

  it("lists orders that ended at the close with their reason", async () => {
    const expired = order({ id: 3, status: "CANCELLED", expires_at: 1_792_440_000, closed_at: 1_792_440_000,
      reason: "Good for the day: the price wasn't reached before the close." });
    const user = show([], { CANCELLED: [expired] });
    await user.click(await screen.findByRole("tab", { name: /Orders/ }));
    await user.click(await screen.findByRole("radio", { name: "Ended" }));
    expect(await screen.findByText("Good for the day: the price wasn't reached before the close.")).toBeTruthy();
    expect(screen.getByText("limit, good for the day")).toBeTruthy();
  });
});
