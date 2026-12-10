import { toast } from "sonner";
import { startSignIn } from "@/lib/auth/sign-in";

/** Error toast for a login-required message, with a Sign in action. */
export function toastSignInRequired(message: string): void {
  toast.error(message, { action: { label: "Sign in", onClick: startSignIn } });
}
