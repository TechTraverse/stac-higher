import { Card, CardContent } from "@shared/components/ui/card";
import { Button } from "@shared/components/ui/button";
import type { ReactNode } from "react";
import { AlertCircle } from "lucide-react";

interface ErrorStateProps {
  title?: string;
  message: string;
  /** Optional muted second line under the message. */
  hint?: string;
  onRetry?: () => void;
  /** Optional extra action (e.g. a sign-in button) shown beside Try Again. */
  action?: ReactNode;
}

export function ErrorState({
  title = "Something went wrong",
  message,
  hint,
  onRetry,
  action,
}: ErrorStateProps) {
  return (
    <Card className="border-destructive/50">
      <CardContent className="flex flex-col items-center justify-center py-12 text-center">
        <AlertCircle className="h-12 w-12 text-destructive mb-4" />
        <h3 className="text-lg font-medium mb-2">{title}</h3>
        <p className={`text-sm text-muted-foreground max-w-sm ${hint ? "mb-2" : "mb-4"}`}>
          {message}
        </p>
        {hint && <p className="text-xs text-muted-foreground mb-4 max-w-sm">{hint}</p>}
        {(action || onRetry) && (
          <div className="flex flex-wrap items-center justify-center gap-2">
            {action}
            {onRetry && (
              <Button variant="outline" onClick={onRetry}>
                Try Again
              </Button>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
