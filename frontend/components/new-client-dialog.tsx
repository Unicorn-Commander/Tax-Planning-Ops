"use client";

// The create-client dialog for the v3 Book. It posts to the existing
// POST /clients endpoint (the same one the legacy v1 form used) and, on
// success, opens the new client's Return surface (/c/<id>/return) so the first
// action after naming a client is dropping their 1040. Validation mirrors the
// backend schema (see lib/create-client); errors render as plain text. The
// submit button disables while a request is in flight, so a double click cannot
// create two clients.

import { useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { X } from "lucide-react";
import api from "@/lib/api";
import { useAction } from "@/lib/useAction";
import { Button } from "@/components/kit";
import {
  FILING_STATUSES,
  EMPTY_NEW_CLIENT_FORM,
  validateNewClient,
  buildClientPayload,
  createClientErrorMessage,
  type NewClientForm,
} from "@/lib/create-client";

interface ClientCreated {
  id: string;
}

export function NewClientDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const router = useRouter();
  const [form, setForm] = useState<NewClientForm>(EMPTY_NEW_CLIENT_FORM);
  const [fieldErrors, setFieldErrors] = useState<Partial<Record<keyof NewClientForm, string>>>({});
  const [serverError, setServerError] = useState<string | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);

  const create = useAction(async (): Promise<void> => {
    const errors = validateNewClient(form);
    if (Object.keys(errors).length > 0) {
      setFieldErrors(errors);
      return;
    }
    setFieldErrors({});
    try {
      const res = await api.post<ClientCreated>("/clients", buildClientPayload(form));
      onClose();
      router.push(`/c/${res.data.id}/return`);
    } catch (err) {
      setServerError(createClientErrorMessage(err));
    }
  });

  // Fresh form every time the dialog opens; clear any stale error (field or
  // server). Remember the opener so focus returns to it on close.
  useEffect(() => {
    if (open) {
      openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      setForm(EMPTY_NEW_CLIENT_FORM);
      setFieldErrors({});
      setServerError(null);
    } else if (openerRef.current) {
      openerRef.current.focus();
      openerRef.current = null;
    }
  }, [open]);

  // Escape closes the dialog, but never while a create is in flight (the
  // request may still land; closing mid-flight invites a duplicate client).
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !create.pending) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose, create.pending]);

  if (!open) return null;

  const submit = () => {
    if (create.pending) return; // double-submit guard
    void create.run();
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-[rgba(31,28,23,0.45)] p-4 backdrop-blur-[2px]"
      onClick={() => {
        if (!create.pending) onClose();
      }}
      role="presentation"
    >
      <div
        className="panel w-full max-w-[440px] overflow-hidden"
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-labelledby="new-client-title"
      >
        <div className="flex items-center justify-between border-b border-[var(--g-hairline-soft)] px-5 py-4">
          <h3 id="new-client-title" className="text-[16px] font-semibold tracking-[-0.01em]">
            New client
          </h3>
          <button
            type="button"
            onClick={onClose}
            disabled={create.pending}
            className="rounded-md p-1 text-[var(--g-ink-3)] transition-colors hover:bg-[var(--wash)] disabled:opacity-50"
            aria-label="Close"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            submit();
          }}
        >
        <div className="space-y-4 px-5 py-5">
          <label className="block">
            <span className="mb-1 block font-mono text-[10.5px] uppercase tracking-[0.08em] text-[var(--g-ink-3)]">
              Name
            </span>
            <input
              autoFocus
              value={form.display_name}
              onChange={(e) => setForm({ ...form, display_name: e.target.value })}
              placeholder="e.g. Marcus Webb"
              maxLength={255}
              className="h-10 w-full rounded-[10px] border border-[var(--g-hairline)] bg-[var(--g-surface)] px-3 text-[14px] text-[var(--g-ink)] outline-none focus:border-[var(--agent)]"
            />
            {fieldErrors.display_name ? (
              <span className="mt-1 block text-[12.5px] text-[var(--cliff)]">{fieldErrors.display_name}</span>
            ) : null}
          </label>

          <div className="grid grid-cols-2 gap-3">
            <label className="block">
              <span className="mb-1 block font-mono text-[10.5px] uppercase tracking-[0.08em] text-[var(--g-ink-3)]">
                Filing status
              </span>
              <select
                value={form.filing_status_default}
                onChange={(e) => setForm({ ...form, filing_status_default: e.target.value })}
                className="h-10 w-full rounded-[10px] border border-[var(--g-hairline)] bg-[var(--g-surface)] px-3 text-[14px] text-[var(--g-ink)] outline-none focus:border-[var(--agent)]"
              >
                {FILING_STATUSES.map((f) => (
                  <option key={f.value} value={f.value}>
                    {f.label}
                  </option>
                ))}
              </select>
              {fieldErrors.filing_status_default ? (
                <span className="mt-1 block text-[12.5px] text-[var(--cliff)]">{fieldErrors.filing_status_default}</span>
              ) : null}
            </label>

            <label className="block">
              <span className="mb-1 block font-mono text-[10.5px] uppercase tracking-[0.08em] text-[var(--g-ink-3)]">
                State
              </span>
              <input
                value={form.primary_state}
                onChange={(e) => setForm({ ...form, primary_state: e.target.value.toUpperCase().slice(0, 2) })}
                placeholder="CA"
                aria-label="State (optional)"
                className="h-10 w-full rounded-[10px] border border-[var(--g-hairline)] bg-[var(--g-surface)] px-3 text-[14px] text-[var(--g-ink)] outline-none focus:border-[var(--agent)]"
              />
              {fieldErrors.primary_state ? (
                <span className="mt-1 block text-[12.5px] text-[var(--cliff)]">{fieldErrors.primary_state}</span>
              ) : null}
            </label>
          </div>

          {serverError ? (
            <p className="text-[13px] text-[var(--cliff)]">{serverError}</p>
          ) : null}
        </div>

        <div className="flex justify-end gap-2 border-t border-[var(--g-hairline-soft)] px-5 py-4">
          <Button variant="ghost" type="button" onClick={onClose} disabled={create.pending}>
            Cancel
          </Button>
          <Button variant="ink" type="submit" disabled={create.pending || !form.display_name.trim()}>
            {create.pending ? "Creating…" : "Create client"}
          </Button>
        </div>
        </form>
      </div>
    </div>
  );
}
