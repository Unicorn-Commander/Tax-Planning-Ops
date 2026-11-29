"use client";

// The FILE shell (§0.5) — posture-agnostic, byte-identical for individual /
// company / firm-client. The file is the context: the FileTopbar carries the
// client crumb, and the whole subtree is scoped to the client's stable hue
// (--chue) so avatars + accents inherit it. Reuses the existing
// ClientOverviewProvider (extend, don't replace).

import { use, useEffect } from "react";
import { useRouter } from "next/navigation";
import { ClientOverviewProvider } from "@/components/client-overview";
import { Env } from "@/components/kit";
import { hueForClient } from "@/components/kit";
import { FileTopbar } from "../../shell";

export default function FileLayout({
  children,
  params,
}: {
  children: React.ReactNode;
  params: Promise<{ clientId: string }>;
}) {
  const { clientId } = use(params);
  const router = useRouter();

  // "new" is not a client id. A direct visit to /c/new or /c/new/* must never
  // hit the overview fetch (which 422s on a non-UUID id); send it to the book
  // with the create-client dialog open instead. Returning null before the
  // provider mounts means no /clients/new/overview request is ever made.
  const isNew = clientId === "new";
  useEffect(() => {
    if (isNew) router.replace("/book?new=1");
  }, [isNew, router]);
  if (isNew) return null;

  return (
    <ClientOverviewProvider clientId={clientId}>
      <Env clientId={clientId} hue={hueForClient(clientId)} className="min-h-screen">
        <FileTopbar clientId={clientId} />
        <main className="min-w-0">{children}</main>
      </Env>
    </ClientOverviewProvider>
  );
}
