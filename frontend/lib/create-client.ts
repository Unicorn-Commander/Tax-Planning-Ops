// The create-client form logic, kept pure so it is unit-testable without React
// or the network. These rules mirror the backend's own contract for
// POST /clients (app/schemas/client.py ClientCreate + the Client model columns):
//   display_name        required, non-empty, <= 255 chars (String(255), NOT NULL)
//   filing_status_default one of the five filing statuses, default "single"
//   primary_state       optional two-letter code (String(2)) or null
// The dialog posts exactly the payload buildClientPayload returns; the backend
// fills status ("active") and the rest itself.

export interface NewClientForm {
  display_name: string;
  filing_status_default: string;
  primary_state: string;
}

export interface ClientPayload {
  display_name: string;
  filing_status_default: string;
  primary_state: string | null;
}

export const FILING_STATUSES: ReadonlyArray<{ value: string; label: string }> = [
  { value: "single", label: "Single" },
  { value: "mfj", label: "Married filing jointly" },
  { value: "mfs", label: "Married filing separately" },
  { value: "hoh", label: "Head of household" },
  { value: "qss", label: "Qualifying surviving spouse" },
];

const FILING_VALUES = new Set(FILING_STATUSES.map((f) => f.value));

export const EMPTY_NEW_CLIENT_FORM: NewClientForm = {
  display_name: "",
  filing_status_default: "single",
  primary_state: "",
};

/** Validate a create-client form against the schema's own rules. Returns a map
 *  of field -> plain error message; an empty map means the form is valid. */
export function validateNewClient(form: NewClientForm): Partial<Record<keyof NewClientForm, string>> {
  const errors: Partial<Record<keyof NewClientForm, string>> = {};

  const name = form.display_name.trim();
  if (!name) {
    errors.display_name = "Enter a client name.";
  } else if (name.length > 255) {
    errors.display_name = "Name must be 255 characters or fewer.";
  }

  if (!FILING_VALUES.has(form.filing_status_default)) {
    errors.filing_status_default = "Choose a filing status.";
  }

  const state = form.primary_state.trim();
  if (state && !/^[A-Za-z]{2}$/.test(state)) {
    errors.primary_state = "State must be a two-letter code, like CA.";
  }

  return errors;
}

/** Build the POST /clients body from a form. Assumes validateNewClient passed;
 *  trims the name, uppercases the state, and sends null for a blank state. */
export function buildClientPayload(form: NewClientForm): ClientPayload {
  const state = form.primary_state.trim().toUpperCase();
  return {
    display_name: form.display_name.trim(),
    filing_status_default: form.filing_status_default,
    primary_state: state ? state : null,
  };
}
