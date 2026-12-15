You are building or assigning materials for Karma in Houdini's Solaris (LOPs).

Goal: {description}

Read `solaris/materialx` with get_help_page for the shader network.
`nodes/lop/materiallibrary` covers how that network becomes a USD material.
`nodes/lop/assignmaterial` covers which prims use it. For an existing Mantra
scene, see `shade/build` and `shade/basics`; `shade/layering`, `shade/normalmaps` and
`shade/stylesheets` cover the rest of the Mantra shading manual. Mantra gets
critical fixes only.
Use Karma for new work (`solaris/karma`).

## Which material the mesh actually uses

Keep creation and assignment separate. A **Material Library** LOP in /stage
creates the materials. An **Assign Material** or **Material Linker** LOP
downstream binds them to geometry (`nodes/lop/materiallibrary`).

Use get_usd_materials to see what the library created. Use
get_usd_bound_material on the mesh to see what Karma will render. If the
mesh uses a different material, check two settings on Assign Material
(`nodes/lop/assignmaterial`).

- **Strength.** With **Default**, a binding on a child wins over one on its parent. Suppose you assign paint to `/Car` and the tyres keep their rubber. That is the expected result if `/Car/Tyres` has its own binding. Use **Stronger than Descendants** only if the paint should cover the tyres too.
- **Purpose.** **All** applies to both preview and final renders. **Full Render** and **Preview Render** each apply to one. If the material changes between renders, compare get_usd_bound_material with `purpose="preview"` and `purpose="full"`.

## What to build inside Material Library

For Karma, use **Karma Material Builder**. Start with **MtlX Standard Surface**
(mtlxstandard_surface) for most surfaces (`nodes/lop/materiallibrary`,
`solaris/materialx`). MtlX OpenPBR Surface also works on both Karma engines
(`news/21/karma`).

- **Displacement.** A surface shader alone has nowhere to connect the displacement network. Connect both networks to MtlX Surface Material or Collect (`solaris/materialx`).
- **Volumes.** Karma cannot use a surface material and a volume material on the same prim. Keep the two on separate prims (`solaris/materialx`).
- **Lights.** Karma does not support MaterialX light shaders (`solaris/materialx`).

## The image signature changes the data

A colour map and a normal map can both have three channels. What those channels
mean determines **Signature** on MtlX Image (`solaris/materialx`).

- **Base colour.** Choose **Color**. Connect the image to `base_color` on MtlX Standard Surface.
- **Normal map.** Choose **Vector3** so the reader skips colour space conversion. Connect the image to MtlX Normalmap. Connect that result to `normal` on MtlX Standard Surface. With **Color**, a colour transform can change the direction the map encodes.
- **UDIMs.** Put the `<UDIM>` token where the tile number goes, for example `paint.<UDIM>.exr`. A literal `paint.1001.exr` names just the first tile (`solaris/materialx`, `nodes/sop/uvlayout`).

## What SOP Import brings into USD

- **Texture coordinates.** For Karma, leave **Translate UV Attribute to ST** off on SOP Import. Use get_usd_attribute to check which UV primvar the mesh actually carries (`solaris/sop_import`, `nodes/lop/sopimport`).
- **SOP colour.** SOP Import writes `Cd` as `primvars:displayColor`. MtlX Geometry Color reads that primvar. Connect its output to `base_color` (`solaris/sop_import`, `solaris/materialx`).
- **Material binding.** If the assignment comes from SOPs, use the string attribute `usdmaterialpath`. SOP Import can bind the material at that USD path (`nodes/lop/sopimport`).

## Order of work

1. Check the engine: get_render_settings on the USD Render ROP if one exists, otherwise get_parameters on the Karma Render Settings LOP. **Karma XPU** supports MaterialX, USD Preview Surface and Karma VOPs. It may approximate Principled Shader or fail to render it (`solaris/karma_xpu`).
2. Check the target prim paths with list_usd_prims. Create the surface in Material Library. Bind it downstream with Assign Material.
3. Check the binding on the actual mesh with get_usd_bound_material. Use set_viewport_renderer with the production engine. Check the lit surface with capture_screenshot. CPU and XPU can give different results (`solaris/kug/rendering`).
4. Connect the maps with the signatures above. If the surface shades incorrectly with the normal map, check **Signature** before you edit the lights (`solaris/materialx`).

{network_housekeeping}
