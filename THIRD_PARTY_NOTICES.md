# Third-party notices

The add-on itself is MIT licensed — see [LICENSE](LICENSE).

## Bannerlord Editor-Free SDK

The following modules implement the binary Bannerlord asset formats (TPAC packages,
RDC caches, materials, textures, metameshes and vertex streams). They are adapted
from the **Bannerlord Editor-Free SDK** and are redistributed under its MIT license.

* Author: **theartur2000**
* Upstream repository: <https://github.com/theartur2000/bannerlord-editor-free-sdk>
* Copyright: **Copyright (c) 2026 theartur2000**
* License: MIT (full text below and in
  [`LICENSES/Bannerlord-Editor-Free-SDK-MIT.txt`](LICENSES/Bannerlord-Editor-Free-SDK-MIT.txt))

Adapted files:

```
bannerlord_tpac_sdk.py       package / RDC / texture / material tooling
bannerlord_tpac_config.py    paths and format versions
bannerlord_tw_formats.py     engine record layouts
bannerlord_mesh_writer.py    metamesh and vertex stream writer
bannerlord_pngio.py          PNG reading and writing
bannerlord_blender_mesh.py   Blender mesh to metamesh conversion
```

Changes made for this add-on: import paths and module names adapted to the add-on
package, the Blender-side bridge (`bannerlord_blender_mesh.py`) extended with the
armature-space conversion, and the modules are imported directly from the add-on
folder instead of being used as a command-line toolkit.

Everything else in this repository (the Blender add-on, the UI, weight handling,
morph baking, item XML generation, exporter orchestration and documentation) is
original work licensed under the project MIT license.

## MIT license of the Bannerlord Editor-Free SDK

```
MIT License

Copyright (c) 2026 theartur2000

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
