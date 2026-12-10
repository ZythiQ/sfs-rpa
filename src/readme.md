## Peek Plan

### 1. Callgraph Collection

* Configure project (`FFmpeg`) with `Clang -finstrument-functions` for source files ([#](https://gcc.gnu.org/onlinedocs/gcc/Instrumentation-Options.html)).
* Capture `LLVM` bitcode.
* Run `SVF` on capture to infer direct- and indirect-edges ([#](https://github.com/svf-tools/svf)).
* Implement `__cyg_profile_func_enter` and `__cyg_profile_func_exit` to log caller → callee edges.
* Run regression test-suite to collect logs.
* Merge static and dynamic edges from project code (dropping hooks/library calls) with their provenance.

### 2. Developer-Function Collection

* Extract `Git` partitioned history of developer identity, commit hash, line range, and timestamp.
* Parse commit source files with `Clang` to map lines to their containing function.
* Link each mapping to developer identity, file, function, line, commit, date, and type (+/-).

### 3. Compute Developer Zones

* For each developer and partition, map the distinct functions they touched.
* Expand touched functions with exiting call-graph hops (`k`) and group into zones.
* Construct a final unified graph of developers → zones → functions with step 1 and 2's metadata.

### 4. Depict Graph

* Each node (`function`) will be a dot in 2D, direct calls as solid lines, indirect calls as dotted lines; both lines with an arrowhead for call-direction.
* Developer zones will be filled-in colored circles encompassing nodes with transparency.
* Epochs will be depicted separately and selected via dropdown.
* All metadata will be tooltip visible on node-hover.
