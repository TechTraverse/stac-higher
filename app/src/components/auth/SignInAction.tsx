import { Button } from "@stac-higher/shared";
import { LogIn } from "lucide-react";
import { startSignIn } from "@/lib/auth/sign-in";
import { isLoginRequiredError } from "@/lib/stac-api/login-required";

/** A "Sign in" button, only for a login-required error (a 401 from
 * /api/proxy, which only anonymous users get in enforced mode). */
export function SignInAction({ error }: { error: unknown }) {
  if (!isLoginRequiredError(error)) return null;
  return (
    <Button onClick={startSignIn}>
      <LogIn className="h-4 w-4 mr-1.5" />
      Sign in
    </Button>
  );
}
