// TPO-27-P3 (b): the backend lands a failed/expired login on the frontend
// with ?auth_error=state (backend/app/api/auth.py _state_error_redirect).
// The sign-in page must SHOW what happened instead of a silent form. This
// pure helper decides the notice from the page's searchParams so the rule is
// testable without rendering (same pattern as sso-callback-lib.ts).

export const SIGN_IN_EXPIRED_NOTICE = "Your sign-in expired. Please try again.";

export type SearchParamValue = string | string[] | undefined;

export function signInNotice(
  searchParams: Record<string, SearchParamValue> | undefined,
): string | null {
  const value = searchParams?.auth_error;
  const present = Array.isArray(value) ? value.length > 0 : Boolean(value);
  return present ? SIGN_IN_EXPIRED_NOTICE : null;
}
