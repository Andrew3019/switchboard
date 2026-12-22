import { refractor } from "refractor";
import jsx from "refractor/jsx";
import toml from "refractor/toml";
import tsx from "refractor/tsx";

[jsx, tsx, toml].forEach((l) => refractor.register(l));

export { refractor };
