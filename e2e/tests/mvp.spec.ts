// The product's main promise, through a real browser against the real stack:
//   docker compose up --build -d --wait && npx playwright test
//
// SCREENSHOTS=dir saves a picture at each step. RUN_HOST_INSTALL=1 also runs the
// install command from the page, which needs host.docker.internal to reach the
// site (Docker Desktop does; on Linux the site's port is bound to 127.0.0.1 only).

import { execSync } from "node:child_process";
import { expect, type Page, test } from "@playwright/test";

const shots = process.env.SCREENSHOTS;

// Anything the Content-Security-Policy blocks, on any page, is a failure.
const blocked: string[] = [];
test.beforeEach(({ page }) => {
  blocked.length = 0;
  page.on("console", (message) => {
    if (/Content Security Policy/i.test(message.text())) blocked.push(message.text());
  });
});
test.afterEach(() => expect(blocked).toEqual([]));

async function shot(page: Page, name: string) {
  if (shots) await page.screenshot({ path: `${shots}/${name}.png`, fullPage: true });
}

async function signUp(page: Page) {
  await page.goto("/");
  await expect(page).toHaveURL(/signup/);
  await shot(page, "1-signup");
  await page.getByLabel("Email").fill(`e2e-${Date.now()}@example.com`);
  await page.getByLabel("Password").fill("a-good-password");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByTestId("balance")).toHaveText("10,000");
}

const balance = async (page: Page) =>
  Number((await page.getByTestId("balance").textContent())!.replaceAll(",", ""));

test("sign up, run a job, watch it, see its output, and see the credits move", async ({ page }) => {
  await signUp(page);
  await shot(page, "2-run-a-job");

  // The example script runs for about 5 seconds, printing as it goes.
  await page.getByLabel("Stop after").fill("60");
  await page.getByRole("button", { name: "Run job" }).click();

  await expect(page).toHaveURL(/\/jobs\//);
  await expect(page.getByTestId("balance")).toHaveText("9,940"); // 60 held

  // Watch it run: it reaches Running, and output arrives while it does.
  await expect(page.getByTestId("job-state")).toHaveText("Running", { timeout: 60_000 });
  await expect(page.getByTestId("logs")).toContainText("Working on step 1 of 5", { timeout: 15_000 });
  await expect(page.getByTestId("job-state")).toHaveText("Running");
  await shot(page, "3-running");

  await expect(page.getByTestId("job-state")).toHaveText("Finished", { timeout: 30_000 });
  await expect(page.getByTestId("logs")).toContainText("Done");

  // The output file downloads, with the content the job wrote.
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("link", { name: /Download files/ }).click(),
  ]);
  expect(download.suggestedFilename()).toMatch(/^job-.*-output\.tar$/);
  const tar = (await download.createReadStream())!;
  const chunks: Buffer[] = [];
  for await (const chunk of tar) chunks.push(chunk as Buffer);
  expect(Buffer.concat(chunks).toString("latin1")).toContain("The answer is 42");

  // The credits moved: the meter's charge is what left the balance.
  const charged = Number(await page.getByTestId("meter").textContent());
  expect(charged).toBeGreaterThanOrEqual(5);
  expect(charged).toBeLessThanOrEqual(15);
  await expect(page.getByTestId("balance")).toHaveText((10_000 - charged).toLocaleString("en-US"));
  await shot(page, "4-finished");

  // And the history explains it.
  await page.getByRole("link", { name: /credits\. View history/ }).click();
  await expect(page.getByTestId("ledger-amount")).toHaveText([
    `+${60 - charged}`,
    "−60",
    "+10,000",
  ]);
  await shot(page, "5-credits");

  await page.getByRole("link", { name: "Run a job" }).click();
  await expect(page.getByText("Finished")).toBeVisible();
  await shot(page, "6-job-list");
});

test("a job has no network, and a failure says why", async ({ page }) => {
  await signUp(page);
  await page.getByRole("textbox", { name: "Script" }).fill(
    'import socket\ntry:\n    socket.create_connection(("1.1.1.1", 53), timeout=2)\n    print("REACHED")\n' +
      'except OSError as e:\n    print("no network")\nraise SystemExit(7)\n',
  );
  await page.getByRole("button", { name: "Run job" }).click();
  await expect(page.getByTestId("job-state")).toHaveText("Failed", { timeout: 60_000 });
  await expect(page.getByTestId("logs")).toHaveText("no network\n");
  await expect(page.getByText("Exit code 7").first()).toBeVisible();
  await shot(page, "7-failed");
});

test("a Docker image and command runs", async ({ page }) => {
  await signUp(page);
  await page.getByLabel("Docker image and command").check();
  await page.getByRole("combobox", { name: "Image" }).selectOption("alpine:3.20");
  await page.getByRole("textbox", { name: "Command" }).fill('echo "hello from alpine"; id -u');
  await page.getByRole("button", { name: "Run job" }).click();
  await expect(page.getByTestId("job-state")).toHaveText("Finished", { timeout: 60_000 });
  await expect(page.getByTestId("logs")).toHaveText("hello from alpine\n65534\n");
});

test("cancelling a running job stops it and returns the unused credits", async ({ page }) => {
  await signUp(page);
  await page.getByRole("textbox", { name: "Script" }).fill("import time\nprint('started', flush=True)\ntime.sleep(300)\n");
  await page.getByLabel("Stop after").fill("300");
  await page.getByRole("button", { name: "Run job" }).click();
  await expect(page.getByTestId("logs")).toContainText("started", { timeout: 60_000 });
  await page.getByRole("button", { name: "Cancel job" }).click();
  await expect(page.getByTestId("job-state")).toHaveText("Cancelled", { timeout: 15_000 });
  const charged = Number(await page.getByTestId("meter").textContent());
  expect(charged).toBeLessThan(30);
  await expect(page.getByTestId("balance")).toHaveText((10_000 - charged).toLocaleString("en-US"));
});

test("a job you don't own is not visible", async ({ page, browser }) => {
  await signUp(page);
  await page.getByRole("button", { name: "Run job" }).click();
  await expect(page).toHaveURL(/\/jobs\//);
  const url = page.url();

  const other = await browser.newPage({ baseURL: new URL(url).origin });
  await signUp(other);
  await other.goto(url);
  await expect(other.getByRole("heading", { name: "Job not found" })).toBeVisible();
  await other.close();
});

test("logging out requires logging back in", async ({ page }) => {
  await signUp(page);
  await page.getByRole("button", { name: "Log out" }).click();
  await expect(page).toHaveURL(/login/);
  await page.goto("/hosting");
  await expect(page).toHaveURL(/signup/);
});

test("adding a machine shows an install command", async ({ page }) => {
  await signUp(page);
  await page.getByRole("link", { name: "Share a machine" }).click();
  await page.getByLabel("Machine name").fill("My laptop");
  await page.getByRole("button", { name: "Add machine" }).click();

  const install = page.getByTestId("install-command");
  const token = (await page.getByTestId("host-token").textContent())!;
  expect(token).toMatch(/^omh_/);
  await expect(install).toContainText("docker run");
  await expect(install).not.toContainText(token);
  await expect(page.getByTestId("host-status")).toHaveText("Offline");
  await shot(page, "8-add-machine");

});

test("a machine you install runs a stranger's job and earns credits", async ({ page, browser }) => {
  test.skip(!process.env.RUN_HOST_INSTALL, "needs RUN_HOST_INSTALL=1 (see the top of this file)");

  await signUp(page);
  await page.getByRole("link", { name: "Share a machine" }).click();
  await page.getByLabel("Machine name").fill("My laptop");
  await page.getByRole("button", { name: "Add machine" }).click();
  const token = (await page.getByTestId("host-token").textContent())!;
  // There's no terminal here, so the token is piped in where a person would paste it.
  const command = (await page.getByTestId("install-command").textContent())!.replace(" -it ", " -i ");

  // With the demo hosts stopped, this machine is the only place a job can go.
  execSync("docker compose stop demo-host-1 demo-host-2", { cwd: "..", stdio: "ignore" });
  try {
    execSync(command, { input: `${token}\n`, stdio: "pipe" });
    expect(execSync("docker inspect omarket-host").toString()).not.toContain(token);
    await expect(page.getByTestId("host-status")).toHaveText("Online, waiting for jobs", { timeout: 30_000 });
    await shot(page, "9-machine-online");

    const renter = await browser.newPage({ baseURL: new URL(page.url()).origin });
    await signUp(renter);
    await renter.getByRole("button", { name: "Run job" }).click();
    await expect(renter.getByTestId("job-state")).toHaveText("Finished", { timeout: 60_000 });
    await expect(renter.getByText("On My laptop")).toBeVisible();
    const charged = Number(await renter.getByTestId("meter").textContent());
    await renter.close();

    await expect(page.getByTestId("balance")).toHaveText((10_000 + charged).toLocaleString("en-US"));
    await expect(page.getByText(`${charged.toLocaleString("en-US")} credits earned`)).toBeVisible();
    await shot(page, "10-machine-earned");

    execSync("docker rm -f omarket-host", { stdio: "ignore" });
    await expect(page.getByTestId("host-status")).toHaveText("Offline", { timeout: 15_000 });
  } finally {
    execSync("docker rm -f omarket-host; docker volume rm -f omarket-host", { stdio: "ignore" });
    execSync("docker compose start demo-host-1 demo-host-2", { cwd: "..", stdio: "ignore" });
  }
});

test("a script that got into a page as markup can't run", async ({ page }) => {
  await page.goto("/");
  const ran = await page.evaluate(async () => {
    const script = document.createElement("script");
    script.textContent = "window.injected = true";
    document.body.append(script);
    await new Promise((resolve) => setTimeout(resolve, 100));
    return "injected" in window;
  });
  expect(ran).toBe(false);
  expect(blocked).toHaveLength(1); // so the check after every test does see violations
  blocked.length = 0;
});
