# Siftark Trademark Policy

This Trademark Policy explains how you may and may not use the names, logos, and brand identifiers of the **Siftark (纸燕)** open-source project.

---

## 1. Covered Marks

The following names, logos, and identifiers (collectively, the **"Siftark Marks"**) are reserved by the Siftark project maintainers:

- The word marks **"Siftark"** and **"纸燕"** (in any capitalization or stylized form)
- The **Origami Swallow (折纸燕)** emblem and app icon artwork (including the matte charcoal squircle with warm ivory origami swallow and vermilion wing fold)
- Official project identifiers, including the `github.com/siftark` organization namespace, macOS Bundle IDs (`app.siftark.*`), and the Native Messaging Host identifier (`app.siftark.clipper`)

---

## 2. Relationship to the Apache-2.0 License

Siftark's source code is licensed under the **[Apache License, Version 2.0](./LICENSE)**.

You are free to use, study, modify, redistribute, fork, build plugins for, and build commercial products on top of the source code in accordance with Apache-2.0. However, as stated in **Section 6 of the Apache License 2.0**, the copyright and patent license **does not grant permission to use the trade names, trademarks, service marks, or product names of the Licensor**, except as required for reasonable and customary use in describing the origin of the work and reproducing the content of the `NOTICE` file.

---

## 3. Permitted Uses (No Prior Permission Required)

You may use the Siftark word marks without asking for written permission in the following truthful, non-confusing ways:

- **Attribution & Origin**: Stating that your project is derived from or built on Siftark (e.g., *"Based on Siftark"*, *"Forked from Siftark"*, *"Powered by Siftark"*), and retaining required copyright and `NOTICE` notices.
- **Unmodified Official Redistribution**: Redistributing exact, unmodified official source archives or unmodified official release binaries, provided you do not alter the software, bundle extra code, or imply sponsorship.
- **Plugins, Extensions & Integrations**: Describing compatibility with Siftark (e.g., *"Markdown Sync Plugin for Siftark"*, *"Compatible with Siftark `siftark.plugins`"*), provided your product's primary name is distinct and does not begin with or prominently imitate "Siftark" or "纸燕".
- **Editorial, Educational & Community Use**: Referencing Siftark in blog posts, videos, documentation, reviews, academic papers, or community discussions.

---

## 4. Uses That Require Rebranding (Not Permitted Without Written Permission)

Without explicit prior written permission from the Siftark maintainers, you may **not**:

- **Distribute modified builds or forks as "Siftark" or "纸燕"**: If you modify the source code, add private or third-party plugins/overlays into a distributed binary, or ship a custom build to others, you must give your build a distinct name and icon.
- **Reuse official identifiers in unofficial packages**: Do not publish third-party macOS bundles, Homebrew casks, PyPI packages, or browser extension store listings using `app.siftark.desktop`, `app.siftark.clipper`, or the official Origami Swallow icon.
- **Imply official endorsement or affiliation**: Do not use the Siftark Marks in a way that suggests your company, hosted service, plugin, or fork is officially maintained, certified, or endorsed by the Siftark project.
- **Register confusingly similar domains, handles, or trademarks**: Do not register domain names, social handles, app store names, or trademarks containing "Siftark", "纸燕", or confusingly similar variations for related software or services.

---

## 5. Friendly Guide for Forks & Custom Builds

We genuinely welcome Apache-2.0 forks and custom plugin distributions. Siftark's build script (`packaging/macos/build_native.py`) includes built-in flags to make clean rebranding effortless:

1. Choose your own product name and application/extension icons.
2. Override the Bundle ID and Native Messaging Host identifier (`--bundle-id` and `--host-name`) so your build never collides with an installed copy of official Siftark.
3. Retain the `LICENSE` and `NOTICE` files as required by Apache-2.0, and optionally include a clear note such as *"Built on Siftark (Apache-2.0)"*.

*(Personal, private builds compiled solely for your own machine and never redistributed do not need public rebranding.)*

---

## 6. Questions & Permission Requests

If you are unsure whether a planned use complies with this policy, or would like to request written permission for a special use case, please open a discussion or issue on [https://github.com/siftark/siftark](https://github.com/siftark/siftark).
