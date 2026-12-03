//-----------------------------------------------------------------------------
// PTF test-site bootstrap shim. NOT part of upstream Interop-TestSuites: our
// CI workflows (.github/workflows/interop-msascmd.yml and
// .github/workflows/interop-eas-small.yml) copy this file into a suite's
// TestSuite directory and add it to that suite's *_TestSuite.csproj before
// the build, so it compiles into the suite's test assembly. It is injected
// into MS-ASCMD plus the four small EAS suites (MS-ASHTTP, MS-ASPROV,
// MS-ASNOTE, MS-ASCNTC); all five suites' scenario classes call the
// parameterless TestClassBase.Initialize(testContext), which is what this
// shim fronts.
//
// Why it exists: PTF 1.0's TestClassBase constructor resolves a statically
// registered "test site" and throws "Cannot get the test site" if none is
// registered yet. Registration normally happens in each scenario class's
// [ClassInitialize] via TestClassBase.Initialize(testContext), which relied
// on the legacy TestSettings (TMI) runner; modern VSTest removed that mode,
// and the site is not yet registered when the test class constructor runs.
// [AssemblyInitialize] is guaranteed to run before any test class is
// constructed, so the site is registered here, once, up front.
//
// The suite name is derived from the test assembly's file name (for example
// "MS-ASHTTP_TestSuite"): PTF's TestClassBase.Initialize(TestContext)
// overload, which the scenario classes call, derives exactly the same name
// from the test assembly, finds the site already registered under it, and
// reuses it. PTF balances Initialize/Cleanup calls with a class counter; the
// AssemblyInitialize/AssemblyCleanup pair below wraps one extra
// increment/decrement around all class-level pairs, so the Cleanup() here
// drops the counter to zero and triggers PTF's end-of-run cleanup.
//
// Self-deploying configs: the MSTest v1 executor in modern VSTest always
// deploys - it copies the test dll into a fresh timestamped
// TestResults\Deploy_<user> <timestamp>\Out directory and points
// TestContext.TestDeploymentDir there, even with DeploymentEnabled=false in
// the runsettings. PTF resolves <suiteName>.ptfconfig relative to
// TestDeploymentDir (TestClassBase.Initialize passes it to
// ConfigurationDataProvider), so that fresh directory must contain the
// config files. Before registering the site, RegisterPtfTestSite copies the
// top-level files of the staged run directory (RUN_DIR env var, falling
// back to the current directory) into the deployment directory, skipping
// dll/pdb binaries the adapter already deployed.
//-----------------------------------------------------------------------------

using System;
using System.IO;
using Microsoft.Protocols.TestTools;
using Microsoft.VisualStudio.TestTools.UnitTesting;

namespace Microsoft.Protocols.TestSuites.PtfShim
{
    /// <summary>
    /// Registers the PTF test site before any test class is constructed.
    /// </summary>
    [TestClass]
    public class PtfSiteBootstrap
    {
        /// <summary>
        /// Makes the deployment directory self-sufficient, then registers the
        /// PTF test site under the test assembly's name.
        /// </summary>
        /// <param name="context">Test context supplied by the framework.</param>
        [AssemblyInitialize]
        public static void RegisterPtfTestSite(TestContext context)
        {
            string suiteName = System.IO.Path.GetFileNameWithoutExtension(typeof(PtfSiteBootstrap).Assembly.Location);
            EnsurePtfConfigDeployed(context, suiteName);
            TestClassBase.Initialize(context, suiteName);
        }

        /// <summary>
        /// Copies the staged run directory's top-level files into the test
        /// deployment directory when the ptfconfig is not already there, so
        /// PTF can resolve its configuration from TestDeploymentDir.
        /// </summary>
        /// <param name="context">Test context supplied by the framework.</param>
        /// <param name="suiteName">The suite name derived from the test assembly.</param>
        private static void EnsurePtfConfigDeployed(TestContext context, string suiteName)
        {
            string ptfConfigName = suiteName + ".ptfconfig";

            string deploymentDir = context.TestDeploymentDir;
            if (string.IsNullOrEmpty(deploymentDir))
            {
                return;
            }

            if (File.Exists(Path.Combine(deploymentDir, ptfConfigName)))
            {
                return;
            }

            string sourceDir = Environment.GetEnvironmentVariable("RUN_DIR");
            if (string.IsNullOrEmpty(sourceDir))
            {
                sourceDir = Directory.GetCurrentDirectory();
            }

            if (!File.Exists(Path.Combine(sourceDir, ptfConfigName)))
            {
                throw new InvalidOperationException(string.Format(
                    "Cannot find {0} in the test deployment directory '{1}' or the staged run directory '{2}' (RUN_DIR env var, falling back to the current directory).",
                    ptfConfigName,
                    deploymentDir,
                    sourceDir));
            }

            string[] sourceFiles = Directory.GetFiles(sourceDir);
            for (int i = 0; i < sourceFiles.Length; i++)
            {
                string extension = Path.GetExtension(sourceFiles[i]);
                if (string.Equals(extension, ".dll", StringComparison.OrdinalIgnoreCase)
                    || string.Equals(extension, ".pdb", StringComparison.OrdinalIgnoreCase))
                {
                    continue;
                }

                string destination = Path.Combine(deploymentDir, Path.GetFileName(sourceFiles[i]));
                File.Copy(sourceFiles[i], destination, true);
            }
        }

        /// <summary>
        /// Balances the Initialize call above so PTF's class counter reaches
        /// zero and its end-of-run cleanup executes.
        /// </summary>
        [AssemblyCleanup]
        public static void CleanupPtfTestSite()
        {
            TestClassBase.Cleanup();
        }
    }
}
