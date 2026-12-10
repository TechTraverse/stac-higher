import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, cleanup } from "@testing-library/react";
import { ErrorState } from "@stac-higher/shared";
import { SignInAction } from "@/components/auth/SignInAction";
import { toastSignInRequired } from "@/components/auth/signInToast";
import { startSignIn } from "@/lib/auth/sign-in";
import {
  createLoginRequiredError,
  PROXY_SIGN_IN_MESSAGE,
  createProxyNotRegisteredError,
} from "@/lib/stac-api/login-required";

const toastError = vi.hoisted(() => vi.fn());
vi.mock("sonner", () => ({ toast: { error: toastError } }));

function stubLocation(pathname: string, search: string) {
  const loc = { pathname, search, href: "" };
  vi.stubGlobal("location", loc);
  return loc;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  toastError.mockReset();
});

describe("startSignIn", () => {
  it("goes to the login route with the current path and query as returnTo", () => {
    const loc = stubLocation("/browse/x", "?q=a b&c=1");
    startSignIn();
    expect(loc.href).toBe(
      `/api/auth/login?returnTo=${encodeURIComponent("/browse/x?q=a b&c=1")}`,
    );
  });
});

describe("SignInAction", () => {
  it("renders a Sign in button for a login-required error that starts sign-in", () => {
    const loc = stubLocation("/search", "");
    render(<SignInAction error={createLoginRequiredError()} />);
    fireEvent.click(screen.getByRole("button", { name: /sign in/i }));
    expect(loc.href).toBe("/api/auth/login?returnTo=%2Fsearch");
  });

  it.each([
    ["a plain error", new Error("boom")],
    ["a not-registered error", createProxyNotRegisteredError()],
    ["no error", undefined],
  ])("renders nothing for %s", (_n, err) => {
    const { container } = render(<SignInAction error={err} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("ErrorState with the sign-in action", () => {
  it("shows the action beside Try Again", () => {
    render(
      <ErrorState
        message={PROXY_SIGN_IN_MESSAGE}
        onRetry={() => {}}
        action={<SignInAction error={createLoginRequiredError()} />}
      />,
    );
    expect(screen.getByRole("button", { name: /sign in/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /try again/i })).toBeInTheDocument();
  });

  it("shows no sign-in button for other errors", () => {
    render(
      <ErrorState
        message="boom"
        onRetry={() => {}}
        action={<SignInAction error={new Error("boom")} />}
      />,
    );
    expect(screen.queryByRole("button", { name: /sign in/i })).toBeNull();
  });
});

describe("toastSignInRequired", () => {
  it("passes a Sign in action that starts sign-in", () => {
    const loc = stubLocation("/catalogs", "");
    toastSignInRequired(PROXY_SIGN_IN_MESSAGE);
    const [msg, opts] = toastError.mock.calls[0];
    expect(msg).toBe(PROXY_SIGN_IN_MESSAGE);
    expect(opts.action.label).toBe("Sign in");
    opts.action.onClick();
    expect(loc.href).toBe("/api/auth/login?returnTo=%2Fcatalogs");
  });
});
