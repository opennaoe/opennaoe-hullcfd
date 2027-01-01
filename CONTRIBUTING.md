<!-- SPDX-License-Identifier: CC-BY-4.0 -->
<!-- SPDX-FileCopyrightText: 2026 OpenNAOE -->

# Contributing to HullCFD

Use the issue tracker to describe a reproducible problem. Include the version, operating system, calculation method, steps, expected result and observed result. For numerical changes, give the units, reference, comparison conditions and uncertainty where available.

Share only material you have permission to publish. Remove names, local paths and project details from diagnostics. Use the Wigley example if it reproduces the problem.

For a proposed change, start from the `next` branch, keep the change focused, include a regression test and run the [checks](BUILD.md). The `main` branch holds the released version. State the effect on calculated results, existing projects and the two methods. Preserve the applicable licences and attribution. Submit the change to `next` for review. The project decides which changes it takes.

## Sign-off and credit

By contributing code, you agree to distribute it under GPL-3.0-or-later with the applicable additional permissions in [LICENSING.md](LICENSING.md). Other material must be eligible for distribution under the terms that apply to it.

Read the [Developer Certificate of Origin](https://developercertificate.org/). Sign off each commit with `git commit -s` when you can make that certification. Check the name and email address in your Git configuration first. The sign-off is public and permanent. You can use a GitHub no-reply address. Accepted contributions retain their credit.
