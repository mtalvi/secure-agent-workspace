# Beat 2 — The extra layer (about 40 seconds)

**Starting state:** Open the recording diagram at `http://127.0.0.1:18799/architecture.html?stage=0&record=1`. Show the diagram full-screen so the labels are readable. This starts with the agent VM visible and the recording controls hidden. Click the page once so keyboard controls receive focus. The confidential workload and supervisor must already be Ready and correlated with distinct Azure ConfidentialVMs in the verification evidence.

1. **0–12s:** Start with the agent VM. Say: “OpenShell already keeps keys away from the agent.” Press **1** to reveal the supervisor, then say: “Now the supervisor that handles them runs in its own confidential VM.”
2. **12–28s:** Press **2** to reveal Trustee and the two dashed arrows in the manager’s requested order: evidence to Trustee, conditional key release back to the supervisor. Narrate: “The next step is Trustee: release the credential only after the hardware proves what is running.” Keep **Next step · not implemented** visible.
3. **28–40s:** Press **3** to reveal TLS to confidential Qwen. Narrate: “The supervisor connects over verified TLS to our confidential Qwen server. TLS ends inside that VM.” Hold the diagram briefly, then stop.

**Expected result:** The gateway remains visibly outside the confidential VM boundary. The diagram distinguishes implemented TLS/VM isolation from future attestation-gated release. The current credential-copy limitation remains visible in the footer.

**Reset:** Press **0** before each take. Press **R** only if controls are visible. Keys **1 → 2 → 3** reproduce the manager’s supervisor → Trustee → TLS reveal order. Key **4** preserves the **Next: Trustee credential release** closing state for Beat 5a. This clip needs no resource mutation or Secret reveal.

**Do not claim:** Trustee release or tampering rejection works today, that only an attested supervisor ever holds the key, or that no key touches etcd/the gateway. Those are target-state claims from the manager’s supplied diagram, not current behavior. Do not show fabricated release logs or a fake `kbs:///` provider. The deployed Qwen server uses llama.cpp, not vLLM.
