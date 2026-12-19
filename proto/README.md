# Vendored gNMI protos

`gnmi.proto` and `gnmi_ext.proto` are copied unchanged from
[openconfig/gnmi](https://github.com/openconfig/gnmi) at tag `v0.14.1`
(`proto/gnmi/gnmi.proto` and `proto/gnmi_ext/gnmi_ext.proto`). `LICENSE` is that repository's Apache License 2.0,
which covers both files.

`make protos` copies them into `src/vca/device/_gen/`, rewrites the gnmi_ext import line in the copy, and
generates the Python stubs there. These files stay as upstream published them.

SHA-256 of each file as downloaded from the tag:

```
45abf90bfee289544e2430c8ce1b5b10e4f851736a508ddba54d3cf12e82f7b7  gnmi.proto
b0e96bd0c540cf249512783ee5abeb3f0d05805115f18c7d714ac90316981e2e  gnmi_ext.proto
cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30  LICENSE
```
