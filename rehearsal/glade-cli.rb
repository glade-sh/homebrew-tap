# frozen_string_literal: true

# Installs the Glade CLI from the stable release archive for this platform.
class GladeCli < Formula
  desc "Local Apex development and testing CLI"
  homepage "https://glade.sh"
  license "Apache-2.0"

  # Keep the platform-specific archive URLs together in the stable spec.
  # BEGIN GLADE RELEASE
  stable do
    version "0.3.18"
    on_macos do
      on_arm do
        url "https://downloads.glade.sh/v0.3.18/glade_v0.3.18_darwin_arm64.tar.gz"
        sha256 "a8756815401a64b20d33788d660ebcaf2d646bfef56ed2a6acb79d5f21d523d6"
      end
      on_intel do
        url "https://downloads.glade.sh/v0.3.18/glade_v0.3.18_darwin_amd64.tar.gz"
        sha256 "e41dec34a9781e73ec95723323cdc549ede4fe75e82c96515b455a414c1750c0"
      end
    end
    on_linux do
      on_arm do
        url "https://downloads.glade.sh/v0.3.18/glade_v0.3.18_linux_arm64.tar.gz"
        sha256 "158647285bede66d7d24b5a63afb2281d403f4fe87a8bbacc35848894fd73d8c"
      end
      on_intel do
        url "https://downloads.glade.sh/v0.3.18/glade_v0.3.18_linux_amd64.tar.gz"
        sha256 "cff4410e816aa2c0f02f9a677a5df6679c065b4612c85cd4a08c740204883689"
      end
    end
  end
  # END GLADE RELEASE

  depends_on "node@24"

  on_macos do
    depends_on macos: :sequoia
  end

  conflicts_with "glade", because: "both install a glade executable"

  skip_clean "libexec/share/glade"

  def install
    (libexec/"bin").install "glade"
    (libexec/"share").install "share/glade"
    prefix.install "LICENSE", "NOTICE", "THIRD_PARTY_NOTICES"
    (libexec/"bin/install-method").write "homebrew\n"

    root = libexec/"share/glade"
    node_dir = formula_opt_bin("node@24")
    node = (node_dir/"node").to_s.shellescape
    binary = (libexec/"bin/glade").to_s.shellescape
    launcher = <<~SH
      #!/bin/sh
      [ -n "${GLADE_ROOT:-}" ] || GLADE_ROOT=#{root.to_s.shellescape}
      [ -n "${GLADE_NODE:-}" ] || GLADE_NODE=#{node}
      export GLADE_ROOT GLADE_NODE
      export GLADE_VSCODE_VSIX="${GLADE_VSCODE_VSIX:-$GLADE_ROOT/editor/vscode-glade.vsix}"
    SH

    # v0.3.18 reads an existing toolchain lock and discovers Node on PATH.
    if version.to_s == "0.3.18"
      lock = root/".install.lock"
      lock.write ""
      lock.chmod 0644
      launcher += <<~SH
        export PATH="${PATH:+$PATH:}"#{node_dir.to_s.shellescape}
      SH
    end

    launcher += "exec #{binary} \"$@\"\n"
    bin.mkpath
    (bin/"glade").write launcher
    (bin/"glade").chmod 0755

    generate_completions_from_executable(bin/"glade", "completion")
  end

  def caveats
    <<~EOS
      Upgrade with `brew upgrade glade-cli`.
      Run `glade editor install vscode` to install the bundled VS Code extension.
      Use `command -v glade` to check which installation your shell selects.
      Put Homebrew's bin directory before ~/.local/bin if a shell-installed Glade comes first.

      Linux archives are tested on Ubuntu 24.04 (glibc).
    EOS
  end

  test do
    require "json"

    %w[GLADE_HOME GLADE_ROOT GLADE_VSCODE_VSIX GLADE_NODE].each { |key| ENV.delete(key) }
    glade = (bin/"glade").to_s.shellescape
    assert_equal "glade v#{version}", shell_output("#{glade} version").strip
    assert_equal "homebrew\n", (libexec/"bin/install-method").read

    toolchain = JSON.parse(shell_output("#{glade} toolchain status --json"))
    assert_equal true, toolchain.fetch("ok")
    assert_equal (libexec/"share/glade").realpath, Pathname.new(toolchain.fetch("path")).realpath
    assert_predicate libexec/"share/glade/editor/vscode-glade.vsix", :file?

    (testpath/"Sample.cls").write "public class Sample {}\n"
    assert_match '"name": "Sample"', shell_output("#{glade} parse Sample.cls --json")
  end
end
