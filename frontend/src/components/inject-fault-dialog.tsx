"use client";

import { useEffect, useState } from "react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { useInjectFault } from "@/contexts/inject-fault-context";
import { api, type FaultInfo } from "@/lib/api";
import { AlertTriangle, Loader2, Zap } from "lucide-react";
import { toast } from "sonner";

const MECHANISM_LABEL: Record<FaultInfo["mechanism"], string> = {
  chaos: "Chaos Mesh",
  flag: "Feature flag",
  rollout: "Bad rollout",
};

const DISABLED_HELP =
  "Fault injection is off. Start the API with SENTINEL_DEV_MODE=1 and SENTINEL_FAULT_CONTEXT set to the demo's kube context.";

export function InjectFaultDialog() {
  const { isOpen, close } = useInjectFault();
  const [faults, setFaults] = useState<FaultInfo[]>([]);
  const [context, setContext] = useState<string | null>(null);
  const [faultId, setFaultId] = useState<string>("");
  const [loading, setLoading] = useState(false);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!isOpen) return;
    setLoading(true);
    setError(null);
    api
      .listFaults()
      .then((r) => {
        setFaults(r.faults);
        setContext(r.context);
        setFaultId((current) => current || r.faults[0]?.id || "");
        if (!r.context) setError(DISABLED_HELP);
      })
      .catch((e: Error) => setError(e.message.includes(": 404") ? DISABLED_HELP : e.message))
      .finally(() => setLoading(false));
  }, [isOpen]);

  const fault = faults.find((f) => f.id === faultId);

  const handleInject = async () => {
    if (!fault) return;
    setError(null);
    setRunning(true);
    try {
      const res = await api.injectFault(fault.id);
      close();
      window.dispatchEvent(
        new CustomEvent("fault-injected", {
          detail: { id: res.fault, target: res.target, fault: res.fault, duration: 0, startedAt: Date.now() },
        }),
      );
      toast.warning(
        `Injecting ${res.fault} on ${res.target}. Expect ${fault.slos.join(", ") || "its SLOs"} to degrade within a few minutes.`,
      );
    } catch (e) {
      setError((e as Error).message);
      toast.error(`Failed to inject fault: ${(e as Error).message}`);
    } finally {
      setRunning(false);
    }
  };

  const handleClose = () => {
    if (!running) {
      close();
      setError(null);
    }
  };

  return (
    <Dialog open={isOpen} onOpenChange={(open) => !open && handleClose()}>
      <DialogContent className="sm:max-w-lg bg-[#0a0f1e]/90 backdrop-blur-2xl border-slate-700/40 shadow-[0_0_50px_rgba(0,0,0,0.5)] p-0 overflow-hidden">
        <div className="absolute top-0 left-0 right-0 h-1 bg-gradient-to-r from-transparent via-red-500/50 to-transparent" />

        <DialogHeader className="p-6 pb-0">
          <div className="flex items-center gap-3 mb-2">
            <div className="w-10 h-10 rounded-lg bg-red-500/10 flex items-center justify-center border border-red-500/20">
              <Zap className="h-5 w-5 text-red-500 animate-pulse" />
            </div>
            <div>
              <DialogTitle className="text-[16px] font-black uppercase tracking-[0.25em] text-white">Inject a Fault</DialogTitle>
              <p className="text-[10px] font-bold uppercase tracking-wider text-red-500/70">
                {context ? `Context: ${context}` : "Development mode only"}
              </p>
            </div>
          </div>
          <DialogDescription className="text-slate-400 text-xs leading-relaxed font-medium">
            Break the OpenTelemetry Demo on purpose and watch Sentinel detect, diagnose and propose a fix. Faults come
            from the fault catalog (faults/catalog.py).
          </DialogDescription>
        </DialogHeader>

        <div className="p-6 space-y-6">
          {error && (
            <div className="bg-red-500/10 border border-red-500/20 p-3 rounded-lg flex items-center gap-3">
              <AlertTriangle className="h-4 w-4 text-red-500 shrink-0" />
              <p className="text-[11px] font-bold text-red-400 tracking-wide">{error}</p>
            </div>
          )}

          <div className="space-y-2">
            <label className="text-[10px] font-black uppercase tracking-widest text-slate-500">Fault</label>
            <Select value={faultId} onValueChange={setFaultId} disabled={running || loading || faults.length === 0}>
              <SelectTrigger className="bg-slate-950/50 border-slate-800/60 h-10 text-xs font-bold tracking-wider">
                <SelectValue placeholder={loading ? "Loading catalog..." : "Select a fault"} />
              </SelectTrigger>
              <SelectContent className="bg-[#0a0f1e] border-slate-800 shadow-2xl">
                {faults.map((f) => (
                  <SelectItem key={f.id} value={f.id} className="text-xs font-bold tracking-wider focus:bg-red-500/10 focus:text-red-400">
                    {f.id}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          {fault && (
            <div className="p-4 rounded-xl bg-slate-950/50 border border-slate-800/50 relative overflow-hidden space-y-3">
              <div className="absolute inset-0 bg-gradient-to-br from-red-500/5 via-transparent to-transparent opacity-50" />
              <div className="grid grid-cols-3 gap-3 relative z-10">
                <Field label="Target" value={fault.target} />
                <Field label="Mechanism" value={MECHANISM_LABEL[fault.mechanism]} />
                <Field label="SLOs hit" value={fault.slos.join(", ") || "none"} />
              </div>
              <p className="text-[11px] leading-relaxed text-slate-300 font-medium relative z-10">{fault.description}</p>
            </div>
          )}
        </div>

        <DialogFooter className="bg-slate-950/50 p-6 border-t border-slate-800/50 gap-3">
          <Button variant="ghost" onClick={handleClose} disabled={running} className="text-[11px] font-black uppercase tracking-widest text-slate-500 hover:text-white hover:bg-white/5 h-11 px-6">
            Cancel
          </Button>
          <Button
            onClick={handleInject}
            disabled={running || !fault || !context}
            className="bg-red-600 hover:bg-red-500 text-white h-11 px-8 rounded-lg text-[11px] font-black uppercase tracking-[0.2em] shadow-[0_0_20px_rgba(220,38,38,0.3)] transition-all duration-300 hover:scale-[1.02] active:scale-[0.98]"
          >
            {running ? <Loader2 className="h-4 w-4 animate-spin mr-3" /> : <Zap className="h-4 w-4 mr-3" />}
            {running ? "Injecting..." : "Inject"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function Field({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <p className="text-[9px] font-black uppercase tracking-widest text-slate-500">{label}</p>
      <p className="text-[11px] font-mono text-slate-200 mt-0.5">{value}</p>
    </div>
  );
}
