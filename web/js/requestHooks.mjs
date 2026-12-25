// One wrapper per API instance. Match before running expensive hooks and keep
// admission ahead of upload preparation regardless of extension setup order.
const chains = new WeakMap();
export function registerRequestHook(api, name, priority, applies, handle) {
    let hooks = chains.get(api);
    if (!hooks) {
        hooks = [];
        chains.set(api, hooks);
        const fetch = api.fetchApi.bind(api);
        api.fetchApi = function(route, ...args) {
            function next(index, requestArgs) {
                while (index < hooks.length) {
                    const hook = hooks[index++];
                    if (hook.applies(route, requestArgs[0])) {
                        return hook.handle((path, ...rest) => next(index, rest), route, ...requestArgs);
                    }
                }
                return fetch(route, ...requestArgs);
            }
            return next(0, args);
        };
    }
    if (hooks.some(hook => hook.name === name)) return false;
    hooks.push({name, priority, applies, handle});
    hooks.sort((a, b) => a.priority - b.priority);
    return true;
}
