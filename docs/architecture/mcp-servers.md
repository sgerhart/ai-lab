# MCP server placement

**Status:** Direction. Nothing in this page is installed or authorized to run.  
**Updated:** 2026-12-02  
**Intake:** [IWO-079](../work-orders/IWO-079-mcp-server-intake.md)  
**Work orders:** [IWO-080](../work-orders/IWO-080-readonly-third-party-mcp.md)

Studio can call two kinds of MCP. They do not share a host.

## Trusted lookup MCP

VirusTotal report lookups and keyless CVE lookups (NVD, OSV, CISA KEV) are HTTPS clients. They run as a stdio process on the trusted host that invokes them: the Air when an IDE launches the process, or the mini when a listed agent calls it.

They do not need Proxmox, ESXi, or a VM. A container is the wrong place for them. The intake in IWO-079 stores a command, declared tools, a network class, and a credential name. The server stays denied until an operator authorizes it. URL submission to VirusTotal and corpus search stay off the first binding. The API key stays in the Keychain or a gitignored env file.

Those clients call the public internet. The intake names that class `public-https`. `GET /v1/mcp/intake` lists `virustotal` and `cve-lookup` with `listed` false. Gmail is a separate catalog entry: Google hosts it, and the lab does not start it. A finished build registers the catalog server that matches the job and leaves it off. Seeing a row does not install or authorize it.

Sources reviewed 2026-09-26: [mcpservers.org](https://mcpservers.org/), its [security topic](https://mcpservers.org/topics/security-mcp), the Snyk MCP roundup, and [mcp-virustotal](https://github.com/w0h1v/mcp-virustotal). Snyk's own CLI MCP can wait. It sends source to Snyk, and Antares on the Studio already localizes weaknesses in a snapshot.

## Prohibited tool classes on trusted hosts

Active scanners and offensive tool wrappers stay off the Macs. That includes the [FuzzingLabs MCP security hub](https://github.com/FuzzingLabs/mcp-security-hub) and the Snyk roundup entries that drive Nmap, Nuclei, SQLMap, ffuf, masscan, Burp Intruder, Shodan device search, packet capture, or a Kali image. Those projects launch Docker containers. Studio intake rejects a Docker socket. A container on macOS is not a boundary for this work.

```mermaid
flowchart LR
  subgraph trusted["Trusted hosts"]
    air["mac-air IDE"]
    mini["mac-mini agent call"]
    lookup["stdio lookup MCP\nVirusTotal read, CVE"]
  end
  air --> lookup
  mini --> lookup
  lookup -->|"HTTPS, read tools"| vendors["VirusTotal / NVD / OSV"]
```

## What this page does not do

It does not install an MCP server or put a credential in Git. Lookup MCP stays on the trusted side.
